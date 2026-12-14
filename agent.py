import asyncio, contextvars, json, os, random, re, string, sys, threading, time
import inspect

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Coroutine, Dict, Literal
from enum import Enum
import models

from helpers import (
    extract_tools,
    files,
    errors,
    history,
    responses_history,
    tokens,
    context as context_helper,
    dirty_json,
    prompt_cache,
    subagents,
)
from helpers import extension
from helpers.turn_metrics import TurnMetrics
from helpers import turn_journal
from helpers.print_style import PrintStyle
from helpers.native_preview import (
    native_stream_display,
    native_visible_text,
    response_partial_text,
    tool_preview_state,
)

from langchain_core.prompts import (
    ChatPromptTemplate,
)
from langchain_core.messages import SystemMessage, BaseMessage

import helpers.log as Log
from helpers.dirty_json import DirtyJson
from helpers.defer import DeferredTask
from typing import Callable
from helpers.localization import Localization
from helpers.errors import RepairableException, InterventionException, HandledException
from helpers.llm_result import (
    unwrap_envelope_arguments,
    LLMResult,
    RESPONSE_METADATA_KEY,
    function_call_output_item,
    metadata_from_llm_result,
    result_from_metadata,
    unwrap_envelope_arguments,
)
from helpers.litellm_transport import ResponsesTransport, TransportMode
from helpers.responses_tools import build_responses_function_tools, original_tool_name

_NATIVE_TOOL_DESC_CHARS = 240
_TOOL_DOC_HEADING = re.compile(r"^#{1,6}\s")
_HUMAN_ADMISSION = contextvars.ContextVar("human_admission", default=None)


def _compact_tool_description(description: str, *, has_parameters: bool = True) -> str:
    """Shorten a tool doc for the native chat schema.

    Sending the whole markdown doc a second time inside every function schema
    costs ~20k prompt tokens per request (measured). Only compact when the schema
    already declares the arguments; when `parameters.properties` is empty the prose
    is the only place the argument names appear, so it must be kept verbatim.
    """
    text = str(description or "").strip()
    if not text or not has_parameters:
        return text
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    # Drop a leading markdown heading ("### tool_name"); other first lines are
    # real purpose text (MCP/plugin tools) and must survive.
    if _TOOL_DOC_HEADING.match(lines[0]):
        lines = lines[1:]
    summary = "\n".join(lines[:2])
    limit = _NATIVE_TOOL_DESC_CHARS
    if len(summary) > limit:
        summary = summary[: limit - 1].rstrip() + "\u2026"
    return summary


_RESPONSE_STREAM_UPDATE_CHARS = 20
_RESPONSE_STREAM_UPDATE_SECONDS = 0.04
# Every emitted update re-masks and re-renders the entire accumulated text, so the
# update count per stream must stay bounded; otherwise long reasoning is quadratic
# and the UI freezes.
_STREAM_MAX_UPDATES = 120


def _stream_step(accumulated: int) -> int:
    """Character step for the next stream update, widening with stream length."""
    return max(_RESPONSE_STREAM_UPDATE_CHARS, accumulated // _STREAM_MAX_UPDATES)


class AgentContextType(Enum):
    USER = "user"
    TASK = "task"
    BACKGROUND = "background"


_REMOVE_ANY = object()


class AgentContext:

    _contexts: dict[str, "AgentContext"] = {}
    _contexts_lock = threading.RLock()
    # Ids handed out by `generate_id` but not registered yet.
    _reserved_ids: set[str] = set()
    _counter: int = 0
    _notification_manager = None

    @extension.extensible
    def __init__(
        self,
        config: "AgentConfig",
        id: str | None = None,
        name: str | None = None,
        agent0: "Agent|None" = None,
        log: Log.Log | None = None,
        paused: bool = False,
        streaming_agent: "Agent|None" = None,
        created_at: datetime | None = None,
        type: AgentContextType = AgentContextType.USER,
        last_message: datetime | None = None,
        data: dict | None = None,
        output_data: dict | None = None,
        set_current: bool = False,
        _register: bool = True,
    ):
        # initialize context
        self.id = id or AgentContext.generate_id()
        existing = None
        if _register:
            from helpers import persist_chat

            state = persist_chat._lifecycle_state(self.id)
            with state.lock:
                if state.operation is not None:
                    raise persist_chat.LifecycleConflict(f"Chat lifecycle is busy: {self.id}")
                with AgentContext._contexts_lock:
                    existing = AgentContext._contexts.get(self.id)
                    AgentContext._contexts[self.id] = self
                    AgentContext._reserved_ids.discard(self.id)
                state.generation += 1
        if existing and existing.task:
            existing.task.kill()
        if set_current:
            AgentContext.set_current(self.id)

        # initialize state
        self.name = name
        self.config = config
        self.data = data or {}
        self.output_data = output_data or {}
        self.log = log or Log.Log()
        self.log.context = self
        self.paused = paused
        self.streaming_agent = streaming_agent
        self.task: DeferredTask | None = None
        self._turn_state = "ended"
        self._turn_token = None
        self._human_pending = []
        self._human_owned_task = None
        self._non_consuming_task = None
        # Re-registering an id that is already live (hydration, scheduler, plugin
        # lookup) replaces the old instance. Stamping `now()` in that case resets a
        # chat's age to 0s even though no message was added, so inherit the old
        # instance's stamps unless the caller passed explicit ones. Fresh ids still
        # start at `now()`.
        previous_created_at = getattr(existing, "created_at", None)
        previous_last_message = getattr(existing, "last_message", None)
        self.created_at = created_at or previous_created_at or Localization.get().now()
        self.type = type
        # Assign the display number under the lock: two contexts created at the same
        # moment used to read-modify-write `_counter` unsynchronised and could get
        # the SAME `no`, which the sidebar uses as a row identity/fallback label.
        with AgentContext._contexts_lock:
            AgentContext._counter += 1
            self.no = AgentContext._counter
        self.last_message = (
            last_message or previous_last_message or Localization.get().now()
        )

        # initialize agent at last (context is complete now)
        self.agent0 = agent0 or Agent(0, self.config, self)

        # `agent_init` hooks may write history (the initial greeting), which stamps
        # `last_message = now()`. A restored chat must keep the stamp it was given,
        # and a re-registered one must keep the stamp its previous instance had.
        self.last_message = (
            last_message or previous_last_message or self.last_message
        )

    @staticmethod
    def get(id: str):
        with AgentContext._contexts_lock:
            return AgentContext._contexts.get(id, None)

    @staticmethod
    def use(id: str):
        context = AgentContext.get(id)
        if not context and id:
            # Lazy chats: hydrate a saved chat before anything creates a new
            # context with the same id (which would overwrite it on save).
            from helpers import persist_chat

            context = persist_chat.load_chat(id)
        if context:
            AgentContext.set_current(id)
        else:
            AgentContext.set_current("")
        return context

    @staticmethod
    def resolve(id: str):
        """Return a live context, hydrating a saved chat on demand.

        Unlike :meth:`use`, this never switches the thread's current context:
        background handlers (integrations, schedulers, plugins) resolve a target
        chat by id and must not retarget whatever is currently active.
        """
        context = AgentContext.get(id)
        if not context and id:
            from helpers import persist_chat

            context = persist_chat.load_chat(id)
        return context

    @staticmethod
    def current():
        ctxid = context_helper.get_context_data("agent_context_id", "")
        if not ctxid:
            return None
        return AgentContext.get(ctxid)

    @staticmethod
    def set_current(ctxid: str):
        context_helper.set_context_data("agent_context_id", ctxid)

    @staticmethod
    def first():
        with AgentContext._contexts_lock:
            if not AgentContext._contexts:
                return None
            return list(AgentContext._contexts.values())[0]

    @staticmethod
    def all():
        with AgentContext._contexts_lock:
            return list(AgentContext._contexts.values())

    @staticmethod
    def generate_id():
        def generate_short_id():
            return "".join(random.choices(string.ascii_letters + string.digits, k=8))

        from helpers import persist_chat

        while True:
            short_id = generate_short_id()
            # Reserve the id INSIDE the lock so two concurrent callers cannot both
            # observe it free. Returning from inside the `with` looked safe but did
            # not reserve anything: the caller registers the context only later, so
            # a second thread could pass the same check in between.
            with AgentContext._contexts_lock:
                if short_id in AgentContext._contexts or short_id in AgentContext._reserved_ids:
                    continue
                # Lazy chats: never reuse an id that still has a saved chat.
                if persist_chat.chat_file_exists(short_id):
                    continue
                AgentContext._reserved_ids.add(short_id)
                return short_id

    @classmethod
    def get_notification_manager(cls):
        if cls._notification_manager is None:
            from helpers.notification import NotificationManager  # type: ignore

            cls._notification_manager = NotificationManager()
        return cls._notification_manager

    @staticmethod
    def _publish_loaded(context, state, generation, expected_context=None):
        with state.lock:
            with AgentContext._contexts_lock:
                existing = AgentContext._contexts.get(context.id)
                if state.operation is not None or existing is not expected_context or state.generation != generation:
                    return None
                AgentContext._contexts[context.id] = context
                AgentContext._reserved_ids.discard(context.id)
                state.generation += 1
        return context

    @staticmethod
    @extension.extensible
    def remove(id: str, *, expected_context=_REMOVE_ANY, delete_storage=False):
        from helpers import persist_chat

        if delete_storage and expected_context is _REMOVE_ANY:
            raise ValueError("delete_storage requires expected_context")
        state = persist_chat._lifecycle_state(id)
        with state.lock:
            with AgentContext._contexts_lock:
                context = AgentContext._contexts.get(id)
                if expected_context is not _REMOVE_ANY and context is not expected_context:
                    return False if delete_storage else None
                AgentContext._contexts.pop(id, None)
                AgentContext._reserved_ids.discard(id)
            state.generation += 1
            if delete_storage:
                provider_ids = persist_chat._delete_chat_local(id)
        if context and context.task:
            context.task.kill()
        if context:
            # Never leave a background terminal/subordinate task running after its
            # owning context is gone.
            from helpers.task_runtime import cancel_context_tasks_sync

            cancel_context_tasks_sync(context)
        if delete_storage:
            persist_chat._delete_provider_response_ids(provider_ids)
        return True if delete_storage else context

    def get_data(self, key: str, recursive: bool = True):
        # recursive is not used now, prepared for context hierarchy
        return self.data.get(key, None)

    def set_data(self, key: str, value: Any, recursive: bool = True):
        # recursive is not used now, prepared for context hierarchy
        self.data[key] = value

    def get_output_data(self, key: str, recursive: bool = True):
        # recursive is not used now, prepared for context hierarchy
        return self.output_data.get(key, None)

    def set_output_data(self, key: str, value: Any, recursive: bool = True):
        # recursive is not used now, prepared for context hierarchy
        self.output_data[key] = value

    # @extension.extensible
    def output(self):
        # `output_data` is free-form, persisted per chat, and survives resets. It goes
        # FIRST so it cannot shadow the canonical fields below: a stale
        # `output_data["name"]` used to permanently override a real rename (and
        # `id`, `running`, `paused` were hijackable the same way).
        return {
            **self.output_data,
            "id": self.id,
            "name": self.name,
            "created_at": (
                Localization.get().serialize_datetime(self.created_at)
                if self.created_at
                else Localization.get().serialize_datetime(datetime.fromtimestamp(0))
            ),
            "no": self.no,
            "log_guid": self.log.guid,
            "log_version": len(self.log.updates),
            "log_length": len(self.log.logs),
            "paused": self.paused,
            "last_message": (
                Localization.get().serialize_datetime(self.last_message)
                if self.last_message
                else Localization.get().serialize_datetime(datetime.fromtimestamp(0))
            ),
            "type": self.type.value,
            "running": self.is_running(),
        }

    @staticmethod
    def log_to_all(
        type: Log.Type,
        heading: str | None = None,
        content: str | None = None,
        kvps: dict | None = None,
        update_progress: Log.ProgressUpdate | None = None,
        id: str | None = None,  # Add id parameter
        **kwargs,
    ) -> list[Log.LogItem]:
        items: list[Log.LogItem] = []
        for context in AgentContext.all():
            items.append(
                context.log.log(
                    type, heading, content, kvps, update_progress, id, **kwargs
                )
            )
        return items

    @extension.extensible
    def status_step(
        self,
        heading: str = "",
        content: str = "",
        type: str = "util",
        kvps: dict | None = None,
        id: str | None = None,
        bind_to_turn: bool = False,
        **kwargs,
    ):
        """Create a collapsible process/status step bound to this context."""
        from helpers.status_step import StatusStep

        return StatusStep(
            context=self,
            heading=heading,
            content=content,
            type=type,
            kvps=kvps,
            step_id=id,
            bind_to_turn=bind_to_turn,
            **kwargs,
        )

    @extension.extensible
    def kill_process(self):
        with AgentContext._contexts_lock:
            self._turn_token = None
            self._turn_state = "ended"
            self._human_pending = []
            self._human_owned_task = None
            self._non_consuming_task = None
            if self.task:
                self.task.kill()
        from helpers.state_monitor_integration import mark_dirty_for_context
        mark_dirty_for_context(self.id, reason="turn_stopped")

    @extension.extensible
    def reset(self):
        from helpers import message_queue as _message_queue
        from helpers import task_runtime

        task_runtime.clear_pending_wakes(self)
        task_runtime.resume_wakes(self)
        # A reset chat must not inherit a backlog of queued messages. Clearing the
        # log drops the chat's visible history; the queue is dropped with it, and
        # the UI mirror is refreshed by the dirty mark below.
        _message_queue.clear(self)
        # Credentials pasted into this chat were stored as "temporary" files whose
        # paths lived in the history being dropped. Every reset path (WebUI
        # /chat_reset, /chat_remove, external /api_reset_chat) funnels through
        # here; wiring the API handler alone left the user-facing buttons leaking.
        try:
            from helpers import secret_paste

            # Scoped to THIS chat: reset() also runs for parallel tool workers
            # and scheduler cleanup, where a global wipe would delete the paste
            # the running turn is about to read.
            secret_paste.cleanup_pasted_secrets(self.id)
        except Exception:
            pass
        # Clear Chat must also drop this chat's background work. `reset()` keeps
        # the context alive, so `AgentContext.remove`'s cancellation never runs:
        # the job records survived, and a job that finished later started an
        # UNPROMPTED turn in the emptied chat telling the model to collect work
        # whose log had just been wiped.
        try:
            from helpers import task_runtime

            task_runtime.cancel_context_tasks_sync(self)
        except Exception:
            pass
        try:
            self.data.pop("_parallel_jobs", None)
            self.output_data.pop("_parallel_jobs", None)
        except Exception:
            pass
        try:
            from helpers.state_monitor_integration import mark_dirty_for_context

            mark_dirty_for_context(self.id, reason="chat_reset")
        except Exception:
            pass
        self.kill_process()
        try:
            from helpers.status_step import finalize_status_steps_for_context

            finalize_status_steps_for_context(self, status="stopped")
        except Exception:
            pass
        self.log.reset()
        self.agent0 = Agent(0, self.config, self)
        self.streaming_agent = None
        self.paused = False
        # Clear Chat must not leave this chat's stashed pasted credentials on
        # disk. Scoped to THIS chat: reset() also runs for parallel tool workers
        # and scheduler cleanup, where a global wipe would delete the paste the
        # running turn is about to read.
        try:
            from helpers import secret_paste

            secret_paste.cleanup_pasted_secrets(self.id)
        except Exception:
            pass

    @extension.extensible
    def nudge(self):
        self.kill_process()
        self.paused = False
        self.task = self.communicate(
            UserMessage("", system_message=[self.agent0.read_prompt("fw.msg_nudge.md")])
        )
        return self.task

    @extension.extensible
    def get_agent(self):
        return self.streaming_agent or self.agent0

    def is_running(self) -> bool:
        return (self.task and self.task.is_alive()) or False

    def communicate_human(self, msg: "UserMessage"):
        """Admit a human message without replacing another accepted message."""
        token = _HUMAN_ADMISSION.set((self, getattr(msg, "_admission_receipt", None)))
        try:
            return self.communicate(msg, _human=True)
        finally:
            _HUMAN_ADMISSION.reset(token)

    @extension.extensible
    def communicate(
        self, msg: "UserMessage", broadcast_level: int = 1, *,
        only_if_idle: bool = False, _human: bool = False,
    ):
        """Start a turn, or intervene unless the sender requires an idle context."""
        # Agent selection and the communicate start/end hooks stay outside the
        # registry lock. Only the turn admission decision must be atomic.
        current_agent = self.get_agent()
        admission = _HUMAN_ADMISSION.get() if _human else None
        receipt = admission[1] if admission and admission[0] is self else None
        lifecycle = None
        if _human:
            if receipt is not None:
                lifecycle = receipt.lifecycle
            else:
                from helpers import persist_chat
                lifecycle = persist_chat._lifecycle_state(self.id)
        with AgentContext._contexts_lock:
            if _human and (
                lifecycle.operation is not None
                or AgentContext._contexts.get(self.id) is not self
                or (receipt is not None and (
                    receipt.guid != self.log.guid
                    or receipt.generation != lifecycle.generation
                ))
            ):
                raise RuntimeError("Chat changed before message admission")
            running = self.task and self.task.is_alive()
            if running and only_if_idle:
                return None
            self.paused = False
            if _human and running and self._human_owned_task is self.task:
                if self._turn_state != "sealed":
                    self._human_pending.append(msg)
                    if receipt is not None:
                        receipt.committed = True
                    return self.task
                running = False
            predecessor = None
            if _human and running and self._non_consuming_task is self.task:
                predecessor = self.task
                running = False
            if _human and not running:
                # Keep waiters on the old task attached to its original result.
                self.task = None
            if running:
                # set intervention messages to agent(s):
                intervention_agent = current_agent
                while intervention_agent and broadcast_level != 0:
                    intervention_agent.intervention = msg
                    broadcast_level -= 1
                    intervention_agent = intervention_agent.data.get(
                        Agent.DATA_NAME_SUPERIOR, None
                    )
            else:
                token = object()
                self._turn_token = token
                self._turn_state = "pending"
                def own_started(task):
                    if predecessor:
                        task.add_child_task(predecessor)
                        self._non_consuming_task = None
                    self._human_owned_task = task
                    def finish_turn(_future):
                        with AgentContext._contexts_lock:
                            if self._turn_token is not token:
                                return
                            self._turn_state = "ended"
                            self._turn_token = None
                            self._human_owned_task = None
                            self._human_pending = []
                        from helpers.state_monitor_integration import mark_dirty_for_context
                        mark_dirty_for_context(self.id, reason="turn_complete")
                    task.add_done_callback(finish_turn)
                    if receipt is not None:
                        receipt.committed = True
                previous_task = self.task
                previous_future = previous_task._future if previous_task else None
                try:
                    async def run_chain(agent, message):
                        if predecessor:
                            try:
                                await asyncio.wrap_future(predecessor._future)
                            except asyncio.CancelledError:
                                current = asyncio.current_task()
                                with AgentContext._contexts_lock:
                                    active = self._turn_token is token
                                if not predecessor._future.cancelled() or not active or (current and current.cancelling()):
                                    raise
                            except Exception:
                                pass
                            return await self._process_human_chain(agent, message, token, after_external=True)
                        return await self._process_human_chain(agent, message, token)
                    self.task = self.run_task(run_chain, current_agent, msg)
                except BaseException:
                    if self._turn_token is token:
                        started = (
                            self.task is not None
                            and self.task._future is not None
                            and (
                                self.task is not previous_task
                                or self.task._future is not previous_future
                            )
                        )
                        if started:
                            own_started(self.task)
                        else:
                            self._turn_state = "ended"
                            self._turn_token = None
                            if predecessor:
                                self.task = predecessor
                                self._non_consuming_task = predecessor
                    raise
                own_started(self.task)
            task = self.task
            if receipt is not None:
                receipt.committed = True

        return task

    @extension.extensible
    def run_task(
        self, func: Callable[..., Coroutine[Any, Any, Any]], *args: Any,
        _non_consuming: bool = False, _lifecycle_snapshot=None, **kwargs: Any
    ):
        if _non_consuming:
            with AgentContext._contexts_lock:
                if _lifecycle_snapshot is not None:
                    lifecycle, generation, guid = _lifecycle_snapshot
                    if (lifecycle.operation is not None
                        or lifecycle.generation != generation
                        or AgentContext._contexts.get(self.id) is not self
                        or self.log.guid != guid):
                        return None
                if self.task and self.task.is_alive():
                    return None
                self.task = DeferredTask(thread_name=self.__class__.__name__)
                self.task.start_task(func, *args, **kwargs)
                self._non_consuming_task = self.task
                return self.task
        if self.task is self._non_consuming_task:
            self._non_consuming_task = None
        if not self.task:
            self.task = DeferredTask(
                thread_name=self.__class__.__name__,
            )
        self.task.start_task(func, *args, **kwargs)
        return self.task

    async def _process_human_chain(self, agent: "Agent", msg: "UserMessage", token, after_external=False):
        try:
            if after_external:
                response = await self._process_chain(agent, msg, _drain_humans=True)
            else:
                response = await self._process_chain(agent, msg)
            failure = None
        except Exception as exc:
            response = None
            failure = exc
        while True:
            with AgentContext._contexts_lock:
                if self._turn_token is not token:
                    if failure is not None:
                        raise failure
                    return response
                pending = self._human_pending
                self._human_pending = []
                if not pending:
                    self._turn_state = "sealed"
                    if failure is not None:
                        raise failure
                    return response
                agent = self.agent0
            for message in pending:
                agent.hist_add_user_message(message, intervention=True)
            with AgentContext._contexts_lock:
                if self._turn_token is not token:
                    return response
            try:
                response = await agent.monologue()
                await extension.call_extensions_async("process_chain_end", agent=self.get_agent(), data={})
                failure = None
            except Exception as exc:
                failure = exc

    # this wrapper ensures that superior agents are called back if the chat was loaded from file and original callstack is gone
    @extension.extensible
    async def _process_chain(self, agent: "Agent", msg: "UserMessage|str", user=True, *, _drain_humans=False):
        try:
            msg_template = (
                agent.hist_add_user_message(msg)  # type: ignore
                if user
                else agent.hist_add_tool_result(
                    tool_name="call_subordinate", tool_result=msg  # type: ignore
                )
            )
            if _drain_humans:
                with AgentContext._contexts_lock:
                    pending = self._human_pending
                    self._human_pending = []
                for message in pending:
                    agent.hist_add_user_message(message, intervention=True)
            response = await agent.monologue()  # type: ignore
            superior = agent.data.get(Agent.DATA_NAME_SUPERIOR, None)
            if superior:
                response = await self._process_chain(superior, response, False)  # type: ignore

            # call end of process extensions
            await extension.call_extensions_async("process_chain_end", agent=self.get_agent(), data={})

            return response
        except Exception as e:
            await self.handle_exception("process_chain", e)

    @extension.extensible
    async def handle_exception(self, location: str, exception: Exception):
        if exception:
            raise exception # exception handling is done by extensions


@dataclass
class AgentConfig:
    mcp_servers: str
    profile: str = ""
    knowledge_subdirs: list[str] = field(default_factory=lambda: ["default", "custom"])
    additional: Dict[str, Any] = field(default_factory=dict)


@dataclass
class UserMessage:
    message: str
    attachments: list[str] = field(default_factory=list[str])
    system_message: list[str] = field(default_factory=list[str])
    id: str = ""


class LoopData:
    @property
    def current_tool(self):
        return self._current_tool.get()

    @current_tool.setter
    def current_tool(self, tool):
        self._current_tool.set(tool)

    def __init__(self, **kwargs):
        self._current_tool = contextvars.ContextVar(
            f"a0_current_tool_{id(self)}", default=None
        )
        self.iteration = -1
        self.system = []
        self.user_message: history.Message | None = None
        self.history_output: list[history.OutputMessage] = []
        self.protocol_temporary: OrderedDict[str, history.MessageContent] = OrderedDict()
        self.protocol_persistent: OrderedDict[str, history.MessageContent] = OrderedDict()
        self.extras_temporary: OrderedDict[str, history.MessageContent] = OrderedDict()
        self.extras_persistent: OrderedDict[str, history.MessageContent] = OrderedDict()
        self.last_response = ""
        self.params_temporary: dict = {}
        self.params_persistent: dict = {}
        self.current_tool = None

        # override values with kwargs
        for key, value in kwargs.items():
            setattr(self, key, value)


def _is_fallback_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status in (401, 402, 403, 408, 429) or status >= 500
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return True
    try:
        import openai

        if isinstance(
            exc,
            (openai.APIConnectionError, openai.APITimeoutError),
        ):
            return True
    except Exception:
        pass
    return False


def _loop_timing_mark(stage: str) -> None:
    """Opt-in stage marks for inter-call latency (A0_PROMPT_TIMING=1)."""
    if os.environ.get("A0_PROMPT_TIMING") != "1":
        return
    try:
        import tempfile

        with open(os.path.join(tempfile.gettempdir(), "a0-prompt-timing.log"), "a") as fh:
            fh.write(f"{time.time():.3f} loop {stage}\n")
    except Exception:
        pass


def _journal_args(tool_args: dict | None) -> dict:
    """Compact, maskable arg signature for the turn journal (failure clustering).

    Kept small: keys plus a JSON-shaped rendering capped at 400 chars. The
    diagnostics `failure_audit` tool groups failures by this, so an error class
    stays recognisable without storing whole commands.
    """
    if not isinstance(tool_args, dict) or not tool_args:
        return {}
    try:
        rendered = json.dumps(tool_args, sort_keys=True, default=str)
    except Exception:
        rendered = str(tool_args)
    if len(rendered) > 400:
        rendered = rendered[:400] + "…"
    try:
        from helpers.secrets import get_secrets_manager

        rendered = get_secrets_manager(AgentContext.current()).mask_values(rendered)
    except Exception:
        pass
    return {"args": rendered, "arg_keys": sorted(str(key) for key in tool_args)}


def _response_item_slot(loop_data):
    """Persistent home for the live answer bubble (params_temporary resets per iteration)."""
    params = getattr(loop_data, "params_persistent", None)
    return params if isinstance(params, dict) else loop_data.params_temporary


def get_response_item(loop_data):
    """The answer-bubble log item for this turn, wherever it currently lives."""
    slot = _response_item_slot(loop_data)
    item = slot.get("log_item_response")
    if item is None:
        item = loop_data.params_temporary.get("log_item_response")
        if item is not None:
            slot["log_item_response"] = item
    return item


def set_response_item(loop_data, item):
    """Store the answer-bubble log item for the rest of the turn."""
    _response_item_slot(loop_data)["log_item_response"] = item
    loop_data.params_temporary["log_item_response"] = item


def seal_response_item(loop_data):
    """Finish the current response segment before a later segment starts."""
    item = get_response_item(loop_data)
    if item is None:
        return
    kvps = item.kvps or {}
    if kvps.get("finished") is False:
        item.update(kvps={**kvps, "finished": True})
    _response_item_slot(loop_data).pop("log_item_response", None)
    loop_data.params_temporary.pop("log_item_response", None)


# Extras values that are stable across calls, and may therefore move into the
# protocol block (which renders BEFORE the history, inside the provider's cached
# prefix). A whitelist, not a blacklist: a volatile value placed ahead of the
# history would invalidate the whole prompt on every call, so an unknown key
# stays in the extras block after the history, where it costs only its own tail.
#
# `project_file_structure` IS here, on measured evidence rather than intuition:
# it is a workdir tree capped at 20 files / 20 folders / 250 lines (8.8 KB on the
# largest chat), and hoisting it is worth ~1.4 percentage points of cache. It is
# only safe because such a tree changes RARELY -- the project folder behind the
# big chats here had 0 files modified in 24 h and its newest change was 13 days
# old. If a project folder churns, a change costs one full re-process of the
# history (the tree sits ahead of it), so `A0_PROMPT_TREE_IN_PROTOCOL=0` puts it
# back in the tail for churning projects.
STABLE_EXTRAS_KEYS = frozenset(
    {
        "acp_mode",
        "agent_info",
        "durable_rules",
        "parent_project_instructions",
        "project_file_structure",
    }
)


def split_context_values(protocol_values: dict, extras_values: dict) -> tuple[dict, dict]:
    """Return (protocol, volatile_extras) with stable extras moved into protocol.

    Provider prompt caching is prefix-based: everything after the first differing
    byte is re-processed. Protocol renders BEFORE the history, so it is in the
    cached prefix on every turn; extras renders AFTER, so any stable value left
    there is re-billed per call. Stable extras therefore join the protocol block.

    Only keys in `STABLE_EXTRAS_KEYS` move; everything else keeps its place after
    the history. Order is preserved otherwise, so the rendered text differs only
    by position.
    """
    hoist_tree = str(os.environ.get("A0_PROMPT_TREE_IN_PROTOCOL", "1")).strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    protocol = dict(protocol_values)
    volatile: dict = {}
    for key, value in extras_values.items():
        if key in STABLE_EXTRAS_KEYS:
            if key == "project_file_structure" and not hoist_tree:
                volatile[key] = value
            else:
                protocol[key] = value
        else:
            volatile[key] = value
    return protocol, volatile


class Agent:

    DATA_NAME_SUPERIOR = "_superior"
    DATA_NAME_SUBORDINATE = "_subordinate"
    DATA_NAME_CTX_WINDOW = "ctx_window"
    DATA_NAME_RESPONSES_STATE = "responses_state"
    DATA_NAME_RESPONSES_TOOL_NAME_MAP = "responses_tool_name_map"
    DATA_NAME_RESPONSES_COMPUTER_SESSION = "responses_computer_session_id"

    @extension.extensible
    def __init__(
        self, number: int, config: AgentConfig, context: AgentContext | None = None
    ):

        # agent config
        self.config = config

        # agent context
        self.context = context or AgentContext(config=config, agent0=self)

        # non-config vars
        self.number = number
        self.agent_name = f"A{self.number}"

        self.history = history.History(self)  # type: ignore[abstract]
        self.last_user_message: history.Message | None = None
        self.intervention: UserMessage | None = None
        self.data: dict[str, Any] = {}  # free data object all the tools can use

        # Per-turn system-prompt cache state. `monologue` resets it at the start of
        # each outer turn; `prepare_prompt` reads and fills it per model call.
        self._turn_started = 0
        self._prompt_fingerprint_turn = ""
        self._system_prompt_cache: list[str] | None = None
        self._system_prompt_fingerprint = ""
        # `start_prompt` pops `responses_prompt_replacements` every iteration and
        # only the `system_prompt` extensions rebuild it, so a cache hit must
        # restore the snapshot taken when the prompt was built.
        self._system_prompt_replacements_cache: dict[str, str] | None = None

        extension.call_extensions_sync("agent_init", self)

    def _persist_post_mortem(self, status: str) -> None:
        """Persist the chat when the turn ended without running extension hooks."""
        task = getattr(self.context, "task", None)
        if status not in ("stopped", "error") and task and task.is_alive():
            return
        from helpers import persist_chat

        persist_chat.save_tmp_chat(self.context)

    def _finalize_generating_step(self, status: str) -> None:
        """Close every still-spinning step when the turn left it behind."""
        # A completed turn is not a stop: superseded steps read "Superseded", the
        # last step of a stopped/failed turn reads "Stopped"/"Failed".
        label = {"stopped": "Stopped", "error": "Failed"}.get(status, "Done")
        markers = ("Reasoning", "Thinking", "Calling LLM", "Running")

        loop_data = getattr(self, "loop_data", None)
        current = None
        if loop_data is not None:
            current = (getattr(loop_data, "params_temporary", None) or {}).get(
                "log_item_generating"
            )

        targets = []
        if current is not None:
            targets.append(current)
        try:
            for other in list(getattr(getattr(self.context, "log", None), "logs", []) or [])[getattr(self, "_turn_log_start", 0):]:
                if other is not current:
                    targets.append(other)
        except Exception:
            pass

        for item in targets:
            heading = str(getattr(item, "heading", "") or "")
            if not heading or "Responded" in heading or heading.endswith(label):
                continue
            post_mortem = status in ("stopped", "error")
            if item is not current and not any(marker in heading for marker in markers):
                continue
            if item is current and not post_mortem and not any(
                marker in heading for marker in markers
            ):
                continue
            step_label = label if item is current else "Superseded"
            try:
                item.update(heading=f"{self.agent_name}: {step_label}")
            except Exception:
                pass

    def _reset_turn_counters(self) -> None:
        """Per-turn budgets: errors/strikes from an earlier turn must not carry over."""
        self._repairable_tool_errors = 0
        self._empty_answer_strikes = 0

    def _journal_ctx(self) -> str:
        return getattr(getattr(self, "context", None), "id", "")

    @extension.extensible
    async def monologue(self):
        context = self.context
        token = None
        with AgentContext._contexts_lock:
            if getattr(context, "_turn_state", None) == "ended":
                token = object()
                context._turn_token = token
                context._turn_state = "active"
        try:
            return await self._monologue_impl()
        finally:
            if token is not None:
                with AgentContext._contexts_lock:
                    if context._turn_token is token:
                        context._turn_token = None
                        context._turn_state = "ended"
                from helpers.state_monitor_integration import mark_dirty_for_context
                mark_dirty_for_context(context.id, reason="turn_complete")

    async def _monologue_impl(self):
        # The static system prompt is stable for the duration of ONE turn.
        # Do NOT carry it across turns: `system_prompt` extensions also write
        # `loop_data.protocol_persistent` (project instructions, AGENTS.md) and
        # `params_temporary["responses_prompt_replacements"]`, and `loop_data` is
        # rebuilt per monologue — a cross-turn cache hit would silently drop those.
        self._system_prompt_cache = None
        self._system_prompt_replacements_cache = None
        self._prompt_token_ratio = None
        self._turn_started = time.perf_counter()
        self._turn_active = True
        if getattr(self.context, "_turn_state", None) == "pending":
            self.context._turn_state = "active"
        self._reset_turn_counters()
        # Log index at the start of this monologue (not of each retry attempt):
        # cleanup must still see rows minted by an attempt that failed and was
        # retried, or a dangling "Calling LLM..." row survives the turn and the
        # WebUI keeps showing a phantom working step.
        self._turn_log_start = len(
            getattr(getattr(self.context, "log", None), "logs", ())
        )
        try:
            _metrics_model = getattr(self.get_chat_model(), "model_name", "")
        except Exception:
            _metrics_model = ""
        while True:
            # Each outer iteration is a turn attempt: an intervention restarts the
            # loop, so start/journal/metrics must live inside it to pair up.
            #
            # Re-arm the turn flag HERE, not just once before the loop. The
            # per-attempt `finally` clears it, and a retryable critical error
            # (plugins/_error_retry sets `data["exception"] = None` so
            # `handle_exception` returns instead of raising) plus
            # `InterventionException` both fall through to that `finally` and start
            # a fresh attempt. Without this the second attempt ran with
            # `_turn_active == False`: state pushes reported `turn_active: false`
            # (WebUI renders END/step-count/duration mid-turn) and
            # `status_step._is_active` cancelled every later bound step.
            self._turn_active = True
            self._turn_metrics = TurnMetrics(self._journal_ctx(), _metrics_model)
            turn_journal.append(self._journal_ctx(), "turn_start")
            _turn_status = "ok"
            try:
                # loop data dictionary to pass to extensions
                self.loop_data = LoopData(user_message=self.last_user_message)
                # One prompt-cache epoch per turn. The system prompt is cached per
                # model call inside this turn (keyed on a fingerprint of its file
                # inputs); a new turn must not reuse the previous turn's prompt.
                self._turn_started = (getattr(self, "_turn_started", 0) or 0) + 1
                self._prompt_fingerprint_turn = ""
                self._system_prompt_cache = None
                self._system_prompt_replacements_cache = None
                # call monologue_start extensions
                _loop_timing_mark("monologue_start_begin")
                await extension.call_extensions_async(
                    "monologue_start", self, loop_data=self.loop_data
                )
                _loop_timing_mark("monologue_start_done")

                printer = PrintStyle(italic=True, font_color="#b3ffd9", padding=False)

                # let the agent run message loop until he stops it with a response tool
                while True:

                    self.context.streaming_agent = self  # mark self as current streamer
                    self.loop_data.iteration += 1
                    _loop_timing_mark(f"iter_start it={self.loop_data.iteration}")
                    self.loop_data.params_temporary = {}  # clear temporary params
                    seal_response_item(self.loop_data)
                    last_response_stream_full = ""
                    last_response_stream_chars = 0
                    last_response_stream_at = time.monotonic()
                    response_stream_pending = False
                    last_reasoning_stream_full = ""
                    last_reasoning_stream_chars = 0
                    last_reasoning_stream_at = time.monotonic()
                    reasoning_stream_pending = False
                    # Per-turn transport decision; never inherit it from the last turn.
                    self._native_chat_tools = False
                    self._native_responses_turn = False

                    # call message_loop_start extensions
                    await extension.call_extensions_async(
                        "message_loop_start", self, loop_data=self.loop_data
                    )
                    _loop_timing_mark(f"loop_start_ext_done it={self.loop_data.iteration}")
                    await self.handle_intervention()
                    _loop_timing_mark(f"intervention_done it={self.loop_data.iteration}")

                    try:
                        try:
                            from helpers import settings as _settings

                            _max_turns = int(_settings.get_settings().get("agent_max_turns") or 0) or int(__import__("os").environ.get("A0_MAX_TURNS", "0"))
                        except Exception:
                            _max_turns = int(__import__("os").environ.get("A0_MAX_TURNS", "0"))
                        if _max_turns > 0 and self.loop_data.iteration >= _max_turns:
                            _turn_status = "max_turns"
                            turn_journal.append(self._journal_ctx(), "max_turns", limit=_max_turns)
                            result = await self._execute_tool_request(
                                tool_name="response",
                                tool_args={
                                    "text": f"Stopped after {_max_turns} model turns (agent_max_turns)."
                                },
                                message="",
                            )
                            return result

                        try:
                            _turn_timeout = int(
                                _settings.get_settings().get("agent_turn_timeout_seconds") or 0
                            ) or int(__import__("os").environ.get("A0_TURN_TIMEOUT", "0"))
                        except Exception:
                            _turn_timeout = int(__import__("os").environ.get("A0_TURN_TIMEOUT", "0"))
                        _loop_timing_mark(f"limits_done it={self.loop_data.iteration}")
                        if _turn_timeout > 0 and time.perf_counter() - self._turn_started > _turn_timeout:
                            _turn_status = "timeout"
                            turn_journal.append(self._journal_ctx(), "turn_timeout", limit=_turn_timeout)
                            return await self._execute_tool_request(
                                tool_name="response",
                                tool_args={
                                    "text": f"Stopped after {_turn_timeout}s (agent_turn_timeout_seconds)."
                                },
                                message="",
                            )

                        # prepare LLM chain (model, system, history)
                        prompt = await self.prepare_prompt(loop_data=self.loop_data)
                        _loop_timing_mark(f"prompt_ready it={self.loop_data.iteration}")

                        # call before_main_llm_call extensions
                        await extension.call_extensions_async(
                            "before_main_llm_call", self, loop_data=self.loop_data
                        )
                        await self.handle_intervention()
                        _loop_timing_mark(f"before_llm_ext_done it={self.loop_data.iteration}")
                        # Prompt is built; the next visible wait is the provider.
                        # Keep the label honest so "Building prompt" cannot cover
                        # a slow model call. Stub contexts in tests may have no log.
                        try:
                            log = getattr(self.context, "log", None)
                            if log is not None:
                                log.set_progress("Calling model", active=True)
                        except Exception:
                            pass
                        _loop_timing_mark(f"llm_call it={self.loop_data.iteration}")

                        async def reasoning_callback(chunk: str, full: str):
                            nonlocal last_reasoning_stream_full, last_reasoning_stream_chars
                            nonlocal last_reasoning_stream_at, reasoning_stream_pending
                            await self.handle_intervention()
                            if chunk == full:
                                printer.print("Reasoning: ")  # start of reasoning
                            # Pass chunk and full data to extensions for processing
                            stream_data = {"chunk": chunk, "full": full}
                            await extension.call_extensions_async(
                                "reasoning_stream_chunk",
                                self,
                                loop_data=self.loop_data,
                                stream_data=stream_data,
                            )
                            # Stream masked chunk after extensions processed it
                            if stream_data.get("chunk"):
                                printer.stream(stream_data["chunk"])
                            # Log/UI updates re-render the whole reasoning text, so they
                            # must stay bounded: a per-token update is quadratic and
                            # froze the UI on long reasoning blocks.
                            last_reasoning_stream_full = stream_data["full"]
                            reasoning_stream_pending = True
                            now = time.monotonic()
                            if (
                                len(full) - last_reasoning_stream_chars
                                >= _stream_step(len(full))
                                or now - last_reasoning_stream_at
                                >= _RESPONSE_STREAM_UPDATE_SECONDS
                            ):
                                await self.handle_reasoning_stream(last_reasoning_stream_full)
                                last_reasoning_stream_chars = len(full)
                                last_reasoning_stream_at = time.monotonic()
                                reasoning_stream_pending = False

                        tool_scanner = extract_tools.ToolRequestScanner()

                        async def stream_callback(chunk: str, full: str):
                            nonlocal last_response_stream_full, last_response_stream_chars
                            nonlocal last_response_stream_at, response_stream_pending
                            await self.handle_intervention()
                            # output the agent response stream
                            if chunk == full:
                                printer.print("Response: ")  # start of response
                            # Pass chunk and full data to extensions for processing
                            stream_data = {"chunk": chunk, "full": full}
                            await extension.call_extensions_async(
                                "response_stream_chunk",
                                self,
                                loop_data=self.loop_data,
                                stream_data=stream_data,
                            )
                            # Only pay for a full scan/parse once the stream has
                            # actually closed one complete root object. Native turns
                            # dispatch through function_calls; their streamed preview
                            # is a balanced envelope and must not stop the stream.
                            if not getattr(self, "_native_chat_tools", False) and tool_scanner.feed(full):
                                tool_request = extract_tools.extract_tool_request(full)
                                if tool_request is not None:
                                    try:
                                        await self.validate_tool_request(tool_request)
                                    except Exception:
                                        pass
                                    else:
                                        await self.handle_response_stream(stream_data["full"])
                                        response_stream_pending = False
                                        return full.strip()

                            # Stream masked chunk after extensions processed it
                            if stream_data.get("chunk"):
                                printer.stream(stream_data["chunk"])
                            last_response_stream_full = stream_data["full"]
                            response_stream_pending = True
                            if getattr(self, "_native_chat_tools", False):
                                # Retitle the live step as soon as the tool call's
                                # arguments start streaming; otherwise the row only
                                # appears once the call already finished.
                                preview_state = tool_preview_state(
                                    stream_data.get("chunk")
                                ) or tool_preview_state(full)
                                if preview_state:
                                    self._native_tool_step(preview_state)
                                now_native = time.monotonic()
                                if (
                                    len(full) - last_response_stream_chars
                                    >= _stream_step(len(full))
                                    or now_native - last_response_stream_at
                                    >= _RESPONSE_STREAM_UPDATE_SECONDS
                                ):
                                    # The bubble shows public text only. `full` is
                                    # the raw provider stream and can include the
                                    # tool-call envelope, so it is never written verbatim.
                                    #
                                    # Precedence matters: commentary is the text that
                                    # *preceded* the envelope and stops growing the moment
                                    # the answer call starts. Letting it win left the
                                    # bubble frozen on a "Let me ..." preamble while the
                                    # answer streamed invisibly — the "answer shows up out
                                    # of nowhere" report. The partial `text` argument is
                                    # the answer, live, so it wins once it has content.
                                    display = native_stream_display(full)
                                    # Keep the meanings apart for the two other readers:
                                    # `tools/response.py::_fallback_text` wants the answer
                                    # when the call arrives empty, while the step detail
                                    # (`message_loop_result/_40_native_thoughts`) wants the
                                    # preamble it always showed.
                                    self.loop_data.params_temporary[
                                        "_native_answer_preview"
                                    ] = response_partial_text(full)
                                    self.loop_data.params_temporary[
                                        "_native_commentary"
                                    ] = native_visible_text(full)
                                    if display and not self.loop_data.params_temporary.get(
                                        "_native_heading_set"
                                    ):
                                        # Title the generation log once, instead of
                                        # leaving "Calling LLM..." for the whole turn.
                                        self.loop_data.params_temporary[
                                            "_native_heading_set"
                                        ] = True
                                        from extensions.python.before_main_llm_call._10_log_for_stream import (
                                            build_heading,
                                        )

                                        gen_item = self.loop_data.params_temporary.get(
                                            "log_item_generating"
                                        )
                                        if gen_item is not None:
                                            gen_item.update(
                                                heading=build_heading(
                                                    self, "Responding..."
                                                )
                                            )
                                    if display:
                                        kind = "answer" if self.loop_data.params_temporary["_native_answer_preview"] else "commentary"
                                        previous = self.loop_data.params_temporary.get("_native_segment_kind")
                                        if kind == "answer" and previous != "answer":
                                            commentary = self.loop_data.params_temporary["_native_commentary"]
                                            if previous is None and commentary.strip():
                                                await self._native_bubble_write(commentary)
                                                previous = "commentary"
                                            if previous == "commentary" and commentary.strip():
                                                seal_response_item(self.loop_data)
                                                self.loop_data.params_temporary["_native_new_segment"] = True
                                        self.loop_data.params_temporary["_native_segment_kind"] = kind
                                        await self._native_bubble_write(display)
                                        await extension.call_extensions_async(
                                            "response_stream",
                                            self,
                                            loop_data=self.loop_data,
                                            text=display,
                                            parsed={
                                                "headline": "Responding",
                                                "tool_name": "response",
                                                "tool_args": {"text": display},
                                            },
                                        )
                                    last_response_stream_chars = len(full)
                                    last_response_stream_at = now_native
                                response_stream_pending = False
                                return None
                            now = time.monotonic()
                            if (
                                len(full) - last_response_stream_chars
                                >= _stream_step(len(full))
                                or now - last_response_stream_at
                                >= _RESPONSE_STREAM_UPDATE_SECONDS
                            ):
                                await self.handle_response_stream(last_response_stream_full)
                                last_response_stream_chars = len(full)
                                last_response_stream_at = time.monotonic()
                                response_stream_pending = False

                        # call main LLM
                        llm_result = await self.call_chat_model_turn(
                            messages=prompt,
                            response_callback=stream_callback,
                            reasoning_callback=reasoning_callback,
                        )
                        _loop_timing_mark(f"llm_returned it={self.loop_data.iteration}")
                        agent_response = llm_result.response
                        await self.handle_intervention(agent_response)

                        if reasoning_stream_pending:
                            await self.handle_reasoning_stream(last_reasoning_stream_full)

                        if response_stream_pending:
                            await self.handle_response_stream(last_response_stream_full)

                        # Notify extensions to finalize their stream filters
                        await extension.call_extensions_async(
                            "reasoning_stream_end", self, loop_data=self.loop_data
                        )
                        await self.handle_intervention(agent_response)

                        await extension.call_extensions_async(
                            "response_stream_end", self, loop_data=self.loop_data
                        )
                        _loop_timing_mark(f"stream_end it={self.loop_data.iteration}")

                        await self.handle_intervention(agent_response)

                        result_data = {"llm_result": llm_result}
                        await extension.call_extensions_async(
                            "message_loop_result",
                            self,
                            loop_data=self.loop_data,
                            result_data=result_data,
                        )
                        _loop_timing_mark(f"loop_result it={self.loop_data.iteration}")
                        if result_data.get("skip_default_processing"):
                            continue

                        agent_response = llm_result.response
                        log_item = self.loop_data.params_temporary.get("log_item_generating")
                        _loop_timing_mark(f"hist_ai_begin it={self.loop_data.iteration}")
                        assistant_message = self.hist_add_ai_response(
                            agent_response,
                            id=log_item.id if log_item else "",
                            llm_result=llm_result,
                        )
                        tools_result = await self.process_llm_result_tools(llm_result)
                        _loop_timing_mark(f"tools_done it={self.loop_data.iteration}")
                        if tools_result:  # final response of message loop available
                            return tools_result  # break the execution if the task is done

                    # exceptions inside message loop:
                    except Exception as e:
                        await self.handle_exception("message_loop", e)

                    finally:
                        # call message_loop_end extensions
                        if self.context.task and self.context.task.is_alive(): # don't call extensions post mortem
                            await extension.call_extensions_async(
                                "message_loop_end", self, loop_data=self.loop_data
                            )



            # exceptions outside message loop:
            except asyncio.CancelledError:
                # User stop (context.kill_process -> task.cancel). Not a success.
                _turn_status = "stopped"
                raise
            except Exception as e:
                # A user message arriving mid-turn is an intervention, not a
                # failure: label it so metrics/failure_audit do not count it.
                _turn_status = (
                    "intervened" if isinstance(e, InterventionException) else "error"
                )
                await self.handle_exception("monologue", e)
            finally:
                # Finalize any status steps created during the turn before marking turn inactive
                try:
                    from helpers.status_step import finalize_status_steps_for_agent

                    finalize_status_steps_for_agent(self, status=_turn_status)
                except Exception:
                    pass
                self._turn_active = False
                # Only clear OUR mark. A subordinate (`Agent(1, cfg, parent.context)`)
                # shares the parent's context, so unconditionally nulling this left
                # the still-running parent with no streamer: state pushes then report
                # `streaming_agent=None`, and `get_agent()` silently falls back to
                # agent0. The parent overwrites this at its next iteration anyway.
                if self.context.streaming_agent is self:
                    self.context.streaming_agent = None
                # A stopped turn kills the task, so the post-mortem gate below skips
                # monologue_end extensions and the step would spin forever.
                try:
                    self._finalize_generating_step(_turn_status)
                except Exception:
                    pass
                # A killed task skips message_loop_end/_90_save_chat as well, so a chat
                # stopped on its first turn would never reach disk. Sync save only:
                # awaiting here during cancellation unwind can skip turn_end.
                try:
                    self._persist_post_mortem(_turn_status)
                except Exception:
                    pass
                # call monologue_end extensions
                if self.context.task and self.context.task.is_alive(): # don't call extensions post mortem
                    await extension.call_extensions_async(
                        "monologue_end",
                        self,
                        loop_data=self.loop_data,
                        turn_status=_turn_status,
                    )  # type: ignore
                # Authoritative end-of-turn reset. `Log.set_progress(..., active=True)`
                # is the default for EVERY logged item, and plugins emit
                # informational steps from their own monologue_end hook (LCM turn
                # node, skill self-evolve, subagent status). Relying on an ordered
                # extension to clear the flag was fragile: renaming it to `_99`
                # still loses to any later hook, and while the flag stayed set the
                # WebUI never rendered END, the final step count, or the duration.
                # Clearing it here, after every extension has run, cannot be
                # overtaken.
                try:
                    self.context.log.set_initial_progress()
                except Exception:
                    pass
                try:
                    await extension.call_extensions_async(
                        "turn_metrics", self, metrics=self._turn_metrics
                    )
                except Exception:
                    pass
                turn_journal.append(self._journal_ctx(), "turn_end", status=_turn_status)
                turn_journal.compact(self._journal_ctx())
                self._turn_metrics.end(_turn_status)

    @extension.extensible
    async def prepare_prompt(self, loop_data: LoopData) -> list[BaseMessage]:
        self.context.log.set_progress("Building prompt")
        import os as _os
        _timing = _os.environ.get("A0_PROMPT_TIMING") == "1"
        _t0 = time.perf_counter()
        def _pt(stage):
            if not _timing:
                return
            try:
                with open(__import__("tempfile").gettempdir() + "/a0-prompt-timing.log", "a") as fh:
                    fh.write(f"{time.time():.3f} it={loop_data.iteration} {stage} +{time.perf_counter()-_t0:.3f}s\n")
            except Exception:
                pass

        # Memoize subagent path resolution for the whole prompt build, not just
        # `get_system_prompt`. The system prompt is cached across iterations, so
        # on warm turns its path scope never opens -- and every later hook that
        # resolves paths (`RecallRelevantSkills` most of all) paid full disk
        # resolution: 1.1 s of pre-LLM latency in `message_loop_prompts_after`.
        from helpers import subagents as _subagents

        _path_scope = _subagents.path_scope()
        _path_scope.__enter__()
        try:
            # call extensions before setting prompts
            await extension.call_extensions_async(
                "message_loop_prompts_before", self, loop_data=loop_data
            )
            _pt("prompts_before done")

            # set system prompt and message history
            responses_history.start_prompt(loop_data)
            # No prompt fingerprint here. `monologue()` drops
            # `_system_prompt_cache` at the start of every turn, so this first
            # build always REBUILDS and there is no cache to invalidate; the
            # `previous != fingerprint -> clear` comparison it used to guard can
            # never fire (`previous` is written inside this same turn). Computing
            # it cost a measured 45-53 ms per turn -- it stats every prompt file,
            # SKILL.md and plugin manifest -- for a value nothing reads. A second
            # build in the same turn reuses `_system_prompt_cache`, so it needs no
            # fingerprint either. (Mid-turn config changes are handled where they
            # happen: `prompt_cache.bump_epoch()` and `set_settings()` clear their
            # own caches; the system prompt intentionally stays stable across a
            # tool loop -- "prompt edits must not rebuild it mid-loop".)
            # Per-Agent on purpose: `system_prompt` extensions inject per-context state
            # (superordinate parent/children/roles, email handler context), so the
            # fingerprint — which only covers files, profile, project and model — is
            # NOT a sufficient key for sharing the built prompt across agents.
            _pt("fingerprint done")
            cached_system = getattr(self, "_system_prompt_cache", None)
            if cached_system is None:
                # Optional cross-turn reuse (default OFF, fail-closed on an unknown
                # extension set). See `helpers/prompt_cache.py` for the safety contract.
                _reuse_sig = prompt_cache.system_prompt_reuse_signature(self)
                reused = (
                    prompt_cache.get_reused_system_prompt(self, signature=_reuse_sig)
                    if _reuse_sig is not None
                    else None
                )
                if reused is not None:
                    reused_prompt, reused_replacements, reused_protocol = reused
                    if prompt_cache.should_verify_this_turn(self):
                        fresh = await self.get_system_prompt(self.loop_data)
                        fresh_replacements = dict(
                            loop_data.params_temporary.get("responses_prompt_replacements") or {}
                        )
                        fresh_protocol = {
                            k: v
                            for k, v in loop_data.protocol_persistent.items()
                            if k in prompt_cache.PROTOCOL_PERSISTENT_KEYS
                        }
                        # Mid-turn RACE guard, not coverage: `get_reused_system_prompt`
                        # only returned a hit because the stored signature equalled the one
                        # computed moments earlier, so this can fire only if something
                        # mutated a signature input between those two calls (a config write
                        # or a file edit landing inside the build). The coverage that
                        # matters is the prompt/replacements/protocol comparison below;
                        # this arm is cheap insurance, not evidence of it.
                        fresh_sig = prompt_cache.system_prompt_reuse_signature(self)
                        if (
                            list(fresh) != list(reused_prompt)
                            or fresh_protocol != dict(reused_protocol)
                            or dict(fresh_replacements) != dict(reused_replacements or {})
                            or (
                                fresh_sig is not None
                                and _reuse_sig is not None
                                and fresh_sig != _reuse_sig
                            )
                        ):
                            PrintStyle.warning(
                                "system-prompt reuse MISMATCH: using the fresh build "
                                "(the reuse signature is missing an input)"
                            )
                            reused_prompt = list(fresh)
                            reused_replacements = fresh_replacements
                            reused_protocol = fresh_protocol
                    cached_system = list(reused_prompt)
                    self._system_prompt_cache = list(reused_prompt)
                    self._system_prompt_replacements_cache = dict(reused_replacements)
                    loop_data.params_temporary["responses_prompt_replacements"] = dict(
                        reused_replacements
                    )
                    # `_14_project_prompt` is the only writer of the protocol block and
                    # does not run on a reuse hit; without this the request loses the
                    # project instructions and the AGENTS.md chain while the cached
                    # prompt still says to follow them.
                    for _key in prompt_cache.PROTOCOL_PERSISTENT_KEYS:
                        loop_data.protocol_persistent.pop(_key, None)
                    loop_data.protocol_persistent.update(dict(reused_protocol))
                    _pt("system reuse")
                else:
                    cached_system = await self.get_system_prompt(self.loop_data)
                self._system_prompt_cache = list(cached_system)
                # The three `system_prompt` extensions also populate
                # `params_temporary["responses_prompt_replacements"]` via
                # `responses_tools.register_prompt` (main -> native communication
                # swap, tools -> blank the tool text, mcp -> MCP instructions).
                # `start_prompt()` above POPS that key every iteration, and the
                # inner loop clears `params_temporary` entirely, so a cache hit
                # would skip the extensions and leave the dict EMPTY: the tools
                # prompt stops being blanked and the native/MCP replacements
                # vanish from the real request. Measured: 2 entries on
                # iteration 1, 0 on a cache hit. Cache them with the prompt.
                self._system_prompt_replacements_cache = dict(
                    loop_data.params_temporary.get("responses_prompt_replacements") or {}
                )
                prompt_cache.store_reused_system_prompt(
                    self,
                    self._system_prompt_cache,
                    self._system_prompt_replacements_cache,
                    protocol=dict(
                        getattr(loop_data, "protocol_persistent", None) or {}
                    ),
                    signature=_reuse_sig,
                )
            else:
                cached_replacements = getattr(
                    self, "_system_prompt_replacements_cache", None
                )
                if cached_replacements:
                    loop_data.params_temporary["responses_prompt_replacements"] = dict(
                        cached_replacements
                    )
            loop_data.system = list(cached_system)
            _pt("system done")
            loop_data.history_output = self.history.output()
            _pt("history done")
            _pt("system+history done")

            # and allow extensions to edit them
            await extension.call_extensions_async(
                "message_loop_prompts_after", self, loop_data=loop_data
            )
            _pt("prompts_after done")

            # concatenate system prompt and remove JSON fence markers from examples
            system_text = files.remove_code_fences(
                "\n\n".join(loop_data.system), language="json"
            )

            # Provider prompt caching is prefix-based: everything after the first
            # byte that differs is re-processed. Protocol renders BEFORE the
            # history, so it is inside the cached prefix on every turn; extras
            # renders AFTER the history, so anything stable left there is paid for
            # again on each call. Measured on this tree: extras carried ~12.6 KB of
            # stable state (`project_file_structure` 8.8 KB, `durable_rules` 3 KB)
            # behind the appended message, i.e. re-billed every turn.
            #
            # Stable extras therefore move into the protocol block. Only genuinely
            # per-call values stay after the history, and they are ordered last so
            # they are the only uncached tail.
            _protocol_values, _volatile_extras = split_context_values(
                {**loop_data.protocol_persistent, **loop_data.protocol_temporary},
                {**loop_data.extras_persistent, **loop_data.extras_temporary},
            )
            protocol = self._build_context_message(
                "agent.context.protocol.md",
                "protocol",
                _protocol_values,
                include_empty=False,
            )
            extras = self._build_context_message(
                "agent.context.extras.md",
                "extras",
                _volatile_extras,
                include_empty=True,
            )
            # Which volatile blocks actually own the uncached tail? Provider
            # caching is prefix-based and extras renders AFTER the history, so
            # every appended message invalidates all of it; the per-call miss is
            # that block's size. Measured on this tree: `prompt_prev -
            # cached_next` has a median of ~3.5k tokens, the whole gap to 99% at
            # 190k prompts. Sizes are logged only under A0_PROMPT_TIMING, next to
            # the phase marks, so a future trim targets the real owner instead of
            # a guess.
            if _timing:
                try:
                    sizes = " ".join(
                        f"{k}={len(str(v))}" for k, v in _volatile_extras.items()
                    )
                    _pt(f"extras_volatile {len(str(extras))}b {sizes}")
                except Exception:
                    pass
            loop_data.protocol_temporary.clear()
            loop_data.extras_temporary.clear()

            # convert protocol + history + extras to LLM format
            history_langchain: list[BaseMessage] = history.output_langchain(
                protocol + loop_data.history_output + extras
            )

            # build full prompt from system prompt, protocol, message history and extras
            full_prompt: list[BaseMessage] = [
                SystemMessage(content=system_text),
                *history_langchain,
            ]
            full_text = ChatPromptTemplate.from_messages(full_prompt).format()
            # Chat Completions never reads this replay snapshot; recording it costs a
            # second full history conversion on every model iteration.
            if responses_history.uses_responses_api(self):
                responses_history.remember_prompt(loop_data, full_text, full_prompt[0], protocol)

        finally:
            _path_scope.__exit__(None, None, None)

        # store as last context window content
        _pt("render done")
        # Exact counting is a cold tiktoken encode of the whole prompt (~1.2 s at
        # 150k tokens) and the cache misses on every iteration because tool
        # results change the text. Iteration 0 keeps the exact count — auto
        # compaction and the UI read it once per turn — and later iterations
        # scale the chars-per-token ratio measured on it.
        if loop_data.iteration <= 0 or not getattr(self, "_prompt_token_ratio", None):
            # The count itself lives in `tokens.prompt_token_count` so the test
            # exercises the same code path instead of a copy. It reuses the previous
            # prompt's count when this prompt is a pure append (~5 ms vs ~86 ms) and
            # full-encodes for any other shape. `_prompt_token_count` holds the
            # previous role="system" text plus its RAW count; it is intentionally
            # NOT cleared per turn, because the previous turn's prompt is exactly
            # what makes the append fast. The text is the same object as
            # `ctx_window["text"]`, so this keeps no extra copy alive.
            previous = getattr(self, "_prompt_token_count", None)
            prompt_tokens, raw_tokens = tokens.prompt_token_count(previous, full_text)
            self._prompt_token_count = (full_text, raw_tokens)
            self._prompt_token_ratio = (
                prompt_tokens / len(full_text) if full_text else 0.0
            )
        else:
            prompt_tokens = int(len(full_text) * self._prompt_token_ratio)
        self.set_data(
            Agent.DATA_NAME_CTX_WINDOW,
            {
                "text": full_text,
                "tokens": prompt_tokens,
            },
        )
        _pt("tokens done")

        return full_prompt

    def _build_context_message(
        self,
        prompt_file: str,
        variable_name: str,
        values: dict[str, history.MessageContent],
        include_empty: bool,
    ) -> list[history.OutputMessage]:
        if not include_empty and not values:
            return []

        return history.Message(  # type: ignore[abstract]
            False,
            content=self.read_prompt(
                prompt_file,
                **{variable_name: dirty_json.stringify(values, separators=(",", ":"))},
            ),
        ).output()

    @extension.extensible
    async def handle_exception(self, location: str, exception: Exception):
        if exception:
            raise exception # exception handling is done by extensions

        # exception_data = {"exception": exception}
        # await self.call_extensions(
        #     "message_loop_exception", exception_data=exception_data
        # )

        # # If extensions cleared the exception, continue.
        # if not exception_data.get("exception"):
        #     return

        # # Backwards-compatible fallback (should normally be handled by _90 extension).
        # exception = exception_data["exception"]
        # if isinstance(exception, HandledException):
        #     raise exception
        # elif isinstance(exception, asyncio.CancelledError):
        #     PrintStyle(font_color="white", background_color="red", padding=True).print(
        #         f"Context {self.context.id} terminated during message loop"
        #     )
        #     raise HandledException(exception)

        # else:
        #     error_text = errors.error_text(exception)
        #     error_message = errors.format_error(exception)

        #     # Mask secrets in error messages
        #     PrintStyle(font_color="red", padding=True).print(error_message)
        #     self.context.log.log(
        #         type="error",
        #         content=error_message,
        #     )
        #     PrintStyle(font_color="red", padding=True).print(
        #         f"{self.agent_name}: {error_text}"
        #     )

        #     raise HandledException(exception)  # Re-raise the exception to kill the loop

    @extension.extensible
    async def get_system_prompt(self, loop_data: LoopData) -> list[str]:
        system_prompt: list[str] = []
        await extension.call_extensions_async(
            "system_prompt", self, system_prompt=system_prompt, loop_data=loop_data
        )
        return system_prompt

    @extension.extensible
    def parse_prompt(self, _prompt_file: str, **kwargs):
        dirs = subagents.get_paths(self, "prompts")

        prompt = files.parse_file(
            _prompt_file, _directories=dirs, _agent=self, **kwargs
        )
        if isinstance(prompt, str):
            prompt = prompt.rstrip("\n")
        return prompt

    @extension.extensible
    def read_prompt(self, file: str, **kwargs) -> str:
        dirs = subagents.get_paths(self, "prompts")

        prompt = files.read_prompt_file(file, _directories=dirs, _agent=self, **kwargs)
        if files.is_full_json_template(prompt):
            prompt = files.remove_code_fences(prompt)
        if isinstance(prompt, str):
            prompt = prompt.rstrip("\n")
        return prompt

    def get_data(self, field: str):
        return self.data.get(field, None)

    def set_data(self, field: str, value):
        self.data[field] = value

    @extension.extensible
    def hist_add_message(
        self,
        ai: bool,
        content: history.MessageContent,
        tokens: int = 0,
        id: str = "",
        metadata: dict[str, Any] | None = None,
    ):
        self.context.last_message = Localization.get().now()
        # Allow extensions to process content before adding to history
        content_data = {"content": content}
        extension.call_extensions_sync(
            "hist_add_before", self, content_data=content_data, ai=ai
        )
        return self.history.add_message(
            ai=ai,
            content=content_data["content"],
            tokens=tokens,
            id=id,
            metadata=metadata,
        )

    @extension.extensible
    def hist_add_user_message(self, message: UserMessage, intervention: bool = False):
        self.history.new_topic()  # user message starts a new topic in history

        # load message template based on intervention
        if intervention:
            content = self.parse_prompt(
                "fw.intervention.md",
                message=message.message,
                attachments=message.attachments,
                system_message=message.system_message,
            )
        else:
            content = self.parse_prompt(
                "fw.user_message.md",
                message=message.message,
                attachments=message.attachments,
                system_message=message.system_message,
            )

        # remove empty parts from template
        if isinstance(content, dict):
            content = {k: v for k, v in content.items() if v}

        # add to history
        msg = self.hist_add_message(False, content=content, id=message.id)  # type: ignore
        self.last_user_message = msg
        return msg

    @extension.extensible
    def hist_add_ai_response(
        self, message: str, llm_result: LLMResult | str | None = None, id: str = ""
    ):
        if isinstance(llm_result, str):
            if id:
                raise TypeError("History message ID supplied twice")
            id, llm_result = llm_result, None
        if llm_result is None:
            llm_result = LLMResult.non_llm()
        self.loop_data.last_response = (
            llm_result.repeat_response_text() if llm_result.function_calls else message
        )
        message = llm_result.function_calls_text() or message
        content = self.parse_prompt("fw.ai_response.md", message=message)
        msg = self.hist_add_message(
            True,
            content=content,
            id=id,
            metadata=metadata_from_llm_result(llm_result),
        )
        self._remember_llm_result_state(llm_result, msg)
        return msg

    @extension.extensible
    def hist_add_warning(self, message: history.MessageContent, id: str = ""):
        content = self.parse_prompt("fw.warning.md", message=message)
        return self.hist_add_message(False, content=content, id=id)

    @extension.extensible
    def hist_add_tool_result(self, tool_name: str, tool_result: str, **kwargs):
        msg_id = kwargs.pop("id", "")
        responses_item = kwargs.pop("_responses_output_item", None) or kwargs.pop(
            "responses_item", None
        )
        metadata = (
            {
                RESPONSE_METADATA_KEY: {
                    "input_items": [responses_item],
                    "output_items": [],
                    "mode": "responses",
                    "state": "provider",
                }
            }
            if isinstance(responses_item, dict)
            else None
        )
        data = {
            "tool_name": tool_name,
            "tool_result": tool_result,
            **kwargs,
        }
        extension.call_extensions_sync("hist_add_tool_result", self, data=data)
        return self.hist_add_message(False, content=data, id=msg_id, metadata=metadata)

    def concat_messages(
        self, messages
    ):  # TODO add param for message range, topic, history
        return self.history.output_text(human_label="user", ai_label="assistant")

    @extension.extensible
    def status_step(
        self,
        heading: str = "",
        content: str = "",
        type: str = "util",
        kvps: dict | None = None,
        id: str | None = None,
        bind_to_turn: bool = True,
        **kwargs,
    ):
        """Create a collapsible process/status step bound to this agent."""
        from helpers.status_step import StatusStep

        return StatusStep(
            agent=self,
            heading=heading,
            content=content,
            type=type,
            kvps=kvps,
            step_id=id,
            bind_to_turn=bind_to_turn,
            **kwargs,
        )

    @extension.extensible
    def get_chat_model(self):
        return None

    @extension.extensible
    def get_utility_model(self, purpose: str | None = None):
        return None

    @extension.extensible
    def get_embedding_model(self):
        return None

    @extension.extensible
    async def call_utility_model(
        self,
        system: str,
        message: str,
        callback: Callable[[str], Awaitable[None]] | None = None,
        background: bool = False,
        purpose: str | None = None,
    ):
        sig = inspect.signature(self.get_utility_model)
        if "purpose" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            model = self.get_utility_model(purpose=purpose)
        else:
            model = self.get_utility_model()

        # call extensions
        call_data = {
            "model": model,
            "system": system,
            "message": message,
            "callback": callback,
            "background": background,
            "purpose": purpose,
        }
        await extension.call_extensions_async(
            "util_model_call_before", self, call_data=call_data
        )

        # propagate stream to callback if set
        async def stream_callback(chunk: str, total: str):
            if call_data.get("callback"):
                await call_data["callback"](chunk)

        target_model = call_data.get("model") or model
        response, _reasoning = await target_model.unified_call(
            system_message=call_data["system"],
            user_message=call_data["message"],
            response_callback=stream_callback if call_data.get("callback") else None,
            rate_limiter_callback=(
                self.rate_limiter_callback if not call_data.get("background") else None
            ),
        )

        await extension.call_extensions_async(
            "util_model_call_after", self, call_data=call_data, response=response
        )

        return response

    @extension.extensible
    async def call_chat_model(
        self,
        messages: list[BaseMessage],
        response_callback: Callable[[str, str], Awaitable[str | None]] | None = None,
        reasoning_callback: Callable[[str, str], Awaitable[None]] | None = None,
        background: bool = False,
        explicit_caching: bool = True,
    ):
        response = ""

        # model class
        model = self.get_chat_model()

        # call extensions before
        call_data = {
            "model": model,
            "messages": messages,
            "response_callback": response_callback,
            "reasoning_callback": reasoning_callback,
            "background": background,
            "explicit_caching": explicit_caching,
        }
        await extension.call_extensions_async(
            "chat_model_call_before", self, call_data=call_data
        )

        # call model
        response, reasoning = await call_data["model"].unified_call(
            messages=call_data["messages"],
            reasoning_callback=call_data["reasoning_callback"],
            response_callback=call_data["response_callback"],
            rate_limiter_callback=(
                self.rate_limiter_callback if not call_data["background"] else None
            ),
            explicit_caching=call_data["explicit_caching"],
        )

        await extension.call_extensions_async(
            "chat_model_call_after", self, call_data=call_data, response=response, reasoning=reasoning
        )

        return response, reasoning

    @extension.extensible
    async def call_chat_model_turn(
        self,
        messages: list[BaseMessage],
        response_callback: Callable[[str, str], Awaitable[str | None]] | None = None,
        reasoning_callback: Callable[[str, str], Awaitable[None]] | None = None,
        background: bool = False,
        explicit_caching: bool = True,
    ) -> LLMResult:
        metrics = getattr(self, "_turn_metrics", None)
        started = time.perf_counter()
        first_chunk_at = None
        turn_journal.append(self._journal_ctx(), "model_start")

        from plugins._model_config.helpers import model_config as _mc

        fallbacks = _mc.get_chat_fallback_configs(self)
        got_chunk = False

        async def _resp_wrapped(*args):
            nonlocal got_chunk, first_chunk_at
            got_chunk = True
            if first_chunk_at is None:
                first_chunk_at = time.perf_counter()
            if response_callback:
                return await response_callback(*args)
            return None

        async def _reason_wrapped(*args):
            nonlocal got_chunk, first_chunk_at
            got_chunk = True
            if first_chunk_at is None:
                first_chunk_at = time.perf_counter()
            if reasoning_callback:
                await reasoning_callback(*args)

        candidates: list[object | None] = [None]
        for cfg in fallbacks:
            try:
                candidates.append(_mc.build_chat_model_from_config(cfg))
            except Exception:
                continue
        _loop_timing_mark("candidates_ready")

        for index, candidate in enumerate(candidates):
            try:
                result = await self._call_chat_model_turn(
                    messages,
                    response_callback=_resp_wrapped if response_callback else None,
                    reasoning_callback=_reason_wrapped if reasoning_callback else None,
                    background=background,
                    explicit_caching=explicit_caching,
                    model_override=candidate,
                )
            except asyncio.CancelledError:
                # Stop/kill during a model call: close the span so latency and
                # failure accounting does not see an unterminated model_start.
                turn_journal.append(
                    self._journal_ctx(),
                    "model_end",
                    cancelled=True,
                    duration_s=round(time.perf_counter() - started, 4),
                )
                if metrics:
                    metrics.api(
                        time.perf_counter() - started,
                        error=True,
                        iteration=getattr(getattr(self, "loop_data", None), "iteration", None),
                    )
                raise
            except Exception as exc:
                can_retry = (
                    not got_chunk
                    and index + 1 < len(candidates)
                    and _is_fallback_error(exc)
                )
                if not can_retry:
                    turn_journal.append(
                        self._journal_ctx(),
                        "model_end",
                        error=True,
                        duration_s=round(time.perf_counter() - started, 4),
                    )
                    if metrics:
                        metrics.api(
                            time.perf_counter() - started,
                            error=True,
                            iteration=getattr(getattr(self, "loop_data", None), "iteration", None),
                        )
                    raise
                turn_journal.append(
                    self._journal_ctx(),
                    "model_fallback",
                    index=index + 1,
                    error=type(exc).__name__,
                )
                continue

            _first_chunk_s = (
                round(first_chunk_at - started, 4) if first_chunk_at is not None else None
            )
            turn_journal.append(
                self._journal_ctx(),
                "model_end",
                duration_s=round(time.perf_counter() - started, 4),
                usage=getattr(result, "usage", None) or {},
                **({"first_chunk_s": _first_chunk_s} if _first_chunk_s is not None else {}),
            )
            if metrics:
                metrics.api(
                    time.perf_counter() - started,
                    iteration=getattr(getattr(self, "loop_data", None), "iteration", None),
                    usage=getattr(result, "usage", None),
                    first_chunk_s=_first_chunk_s,
                )
            return result

        raise RuntimeError("no model candidate produced a response")

    async def _call_chat_model_turn(
        self,
        messages: list[BaseMessage],
        response_callback: Callable[[str, str], Awaitable[str | None]] | None = None,
        reasoning_callback: Callable[[str, str], Awaitable[None]] | None = None,
        background: bool = False,
        explicit_caching: bool = True,
        model_override: object | None = None,
    ) -> LLMResult:
        model = model_override or self.get_chat_model()
        model_kwargs = getattr(model, "kwargs", {}) if model else {}
        if isinstance(model_kwargs, dict) and model_kwargs.get("responses_delete_on_chat_delete") is False:
            self.set_data("responses_delete_on_chat_delete", False)
        # Native tools: always for Responses, opt-in for Chat Completions.
        api_mode = model_kwargs.get("a0_api_mode") if isinstance(model_kwargs, dict) else None
        is_responses = TransportMode.from_value(api_mode) is TransportMode.RESPONSES
        import os as _os

        native_tools = (
            is_responses
            or _os.environ.get("A0_NATIVE_TOOLS", "0") == "1"
            or bool(model_kwargs.get("a0_native_tools"))
        )
        response_tools, name_map = (
            build_responses_function_tools(self) if native_tools else ([], {})
        )
        _loop_timing_mark("function_tools_built")
        self.set_data(Agent.DATA_NAME_RESPONSES_TOOL_NAME_MAP, name_map)

        call_data = {
            "model": model,
            "messages": messages,
            "response_callback": response_callback,
            "reasoning_callback": reasoning_callback,
            "background": background,
            "explicit_caching": explicit_caching,
            "a0_responses_function_tools": response_tools,
        }

        previous_state = self._responses_state_for_model(model)
        if previous_state:
            history_counter = int(previous_state.get("history_counter", 0) or 0)
            call_data["previous_response_id"] = previous_state.get("response_id", "")
            call_data["responses_input_items"] = self._responses_input_items_since(
                model,
                history_counter,
            )
        # Only the Responses transports read these items; converting 300+ messages
        # into Responses format on every Chat-Completions call costs ~0.8 s at
        # 150k tokens and the result is dropped by _drop_responses_only_kwargs.
        if is_responses or previous_state:
            call_data["responses_local_input_items"] = (
                ResponsesTransport.input_from_model_messages(model, messages)
            )
        _loop_timing_mark("input_items_ready")

        await extension.call_extensions_async(
            "chat_model_call_before", self, call_data=call_data
        )
        _loop_timing_mark("model_call_hooks_done")

        turn_kwargs = {
            **responses_history.prepare_call(self, call_data),
            "a0_responses_function_tools": call_data.get(
                "a0_responses_function_tools"
            ),
            "responses_local_input_items": call_data.get(
                "responses_local_input_items"
            ),
        }
        _loop_timing_mark("tools_built")
        self._native_chat_tools = bool(native_tools and not is_responses)
        self._native_responses_turn = bool(native_tools and is_responses)
        if native_tools and response_tools and not is_responses:
            # `response` is excluded on purpose: Agent Zero answers with plain
            # assistant content (which streams token-by-token) and the agent routes
            # that text through the `response` tool itself. Providers that burst
            # tool-call arguments at the end would otherwise freeze the answer pane.
            action_tools = []
            for t in response_tools:
                if t.get("name") == "response":
                    continue
                # OpenAI /v1/chat/completions requires tools nested under `function`
                if "function" not in t and "name" in t:
                    action_tools.append({
                        "type": "function",
                        "function": {
                            "name": t["name"],
                            "description": _compact_tool_description(
                                t.get("description", ""),
                                has_parameters=bool(
                                    (t.get("parameters") or {}).get("properties")
                                ),
                            ),
                            "parameters": t.get("parameters", {}),
                        },
                    })
                else:
                    action_tools.append(t)
            turn_kwargs["tools"] = action_tools
            turn_kwargs["tool_choice"] = "auto"
            if _os.environ.get("A0_NATIVE_PARALLEL", "1") != "0":
                turn_kwargs["parallel_tool_calls"] = True
            turn_kwargs["a0_native_tools_prompt"] = True
        for key in (
            "responses_builtin_tools",
            "responses_state",
            "previous_response_id",
            "responses_input_items",
        ):
            if call_data.get(key) is not None:
                turn_kwargs[key] = call_data.get(key)

        llm_result = await call_data["model"].unified_turn(
            messages=call_data["messages"],
            reasoning_callback=call_data["reasoning_callback"],
            response_callback=call_data["response_callback"],
            rate_limiter_callback=(
                self.rate_limiter_callback if not call_data["background"] else None
            ),
            explicit_caching=call_data["explicit_caching"],
            **turn_kwargs,
        )

        downgraded = llm_result.capability.get("builtin_tool_downgrades")
        if downgraded:
            self.context.log.log(
                type="info",
                heading="Responses capability downgrade",
                content=(
                    "Provider rejected Responses built-in tool(s); omitted: "
                    + ", ".join(str(item) for item in downgraded)
                ),
            )

        await extension.call_extensions_async(
            "chat_model_call_after",
            self,
            call_data=call_data,
            response=llm_result.response,
            reasoning=llm_result.reasoning,
        )

        return llm_result

    def _responses_state_for_model(self, model: Any) -> dict[str, Any]:
        state = self.get_data(Agent.DATA_NAME_RESPONSES_STATE)
        if not isinstance(state, dict):
            return {}
        provider_model_key = str(getattr(model, "model_name", "") or "")
        if state.get("provider_model_key") != provider_model_key:
            return {}
        if not state.get("response_id"):
            return {}
        return state

    def _responses_input_items_since(
        self, model: Any, sequence: int
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for message in self.history.messages_since(sequence):
            items.extend(self._responses_input_items_for_message(model, message))
        return items

    def _responses_input_items_for_message(
        self, model: Any, message: history.Message
    ) -> list[dict[str, Any]]:
        result = result_from_metadata(message.metadata)
        if result:
            if message.ai and result.output_items:
                return [item.to_dict() for item in result.output_items]
            if not message.ai and result.input_items:
                return [dict(item) for item in result.input_items]

        output = message.output()
        langchain_messages = history.output_langchain(output)
        return ResponsesTransport.input_from_model_messages(model, langchain_messages)

    def _remember_llm_result_state(
        self, llm_result: LLMResult, history_message: history.Message
    ) -> None:
        if not llm_result.response_id:
            return
        current = self.get_data(Agent.DATA_NAME_RESPONSES_STATE)
        response_ids = []
        if isinstance(current, dict) and isinstance(current.get("response_ids"), list):
            response_ids = [str(item) for item in current["response_ids"] if item]
        if llm_result.response_id not in response_ids:
            response_ids.append(llm_result.response_id)
        self.set_data(
            Agent.DATA_NAME_RESPONSES_STATE,
            {
                "response_id": llm_result.response_id,
                "previous_response_id": llm_result.previous_response_id,
                "provider_model_key": llm_result.provider_model_key,
                "history_counter": history_message.sequence,
                "response_ids": response_ids,
            },
        )

    @extension.extensible
    async def rate_limiter_callback(
        self, message: str, key: str, total: int, limit: int
    ):
        # show the rate limit waiting in a progress bar, no need to spam the chat history
        self.context.log.set_progress(message, True)
        return False

    @extension.extensible
    async def handle_intervention(self, progress: str = ""):
        await self.wait_if_paused()
        with AgentContext._contexts_lock:
            if getattr(self.context, "streaming_agent", None) in (None, self):
                messages = getattr(self.context, "_human_pending", [])
                self.context._human_pending = []
            else:
                messages = []
            msg = self.intervention
            self.intervention = None
        if messages or msg:
            # If a tool was running, save its progress to history
            last_tool = self.loop_data.current_tool
            if last_tool:
                tool_progress = last_tool.progress.strip()
                if tool_progress:
                    self.hist_add_tool_result(last_tool.name, tool_progress)
                    last_tool.set_progress(None)
            if progress.strip():
                self.hist_add_ai_response(progress, llm_result=LLMResult.non_llm())
            for human in messages:
                self.hist_add_user_message(human, intervention=True)
            if msg:
                self.hist_add_user_message(msg, intervention=True)
            raise InterventionException(msg or messages[-1])

    async def wait_if_paused(self):
        while self.context.paused:
            await asyncio.sleep(0.1)

    async def process_llm_result_tools(self, llm_result: LLMResult):
        _loop_timing_mark("builtin_items_begin")
        await self._log_response_builtin_items(llm_result)
        _loop_timing_mark("builtin_items_done")
        function_calls = llm_result.function_calls
        if function_calls:
            import os as _os

            from helpers import tool_runtime

            calls = []
            name_map = self.get_data(Agent.DATA_NAME_RESPONSES_TOOL_NAME_MAP)
            for function_call in function_calls:
                tool_name = original_tool_name(function_call.name, name_map)
                response_item_factory = lambda response, call=function_call: function_call_output_item(
                    call.call_id,
                    response.message,
                )
                calls.append(
                    {
                        "tool_name": tool_name,
                        "tool_args": unwrap_envelope_arguments(
                            tool_name, function_call.arguments
                        ),
                        "message": llm_result.response,
                        "raw_tool_name": tool_name,
                        "responses_item_factory": response_item_factory,
                    }
                )

            parallel_env = _os.environ.get("A0_PARALLEL_TOOLS")
            if parallel_env is not None:
                parallel_enabled = parallel_env != "0"
            else:
                from helpers import settings as _settings

                parallel_enabled = bool(
                    _settings.get_settings().get("agent_parallel_tools", True)
                )
            resolved: list[Any] | None = None
            # `code_execution_tool` is NOT in the default list any more: it holds a
            # per-(context, session) lock for the whole call, so same-session calls
            # serialise on that lock while different sessions run concurrently.
            # Keeping it here forced the entire batch to the sequential loop, which
            # blocked 75 % of real native batches. `response` can end the loop
            # and must stay sequential regardless of environment overrides.
            sequential_tools = {"response"} | {
                item.strip()
                for item in _os.environ.get(
                    "A0_SEQUENTIAL_TOOLS", "response,scheduler"
                ).split(",")
                if item.strip()
            }
            if parallel_enabled and len(calls) > 1 and not any(
                call["tool_name"] in sequential_tools for call in calls
            ):
                resolved = [
                    self._resolve_tool_for_call(
                        call["tool_name"], call["tool_args"], call["message"]
                    )
                    for call in calls
                ]
                if all(
                    tool is not None
                    and tool_runtime.can_run_concurrently(
                        tool, **call["tool_args"]
                    )
                    for call, tool in zip(calls, resolved)
                ):
                    PrintStyle.debug(
                        "tool batch: "
                        + ", ".join(call["tool_name"] for call in calls)
                        + " (concurrent)"
                    )
                    return await self._execute_tool_request_batch(
                        calls, prepared_tools=resolved
                    )

            for index, call in enumerate(calls):
                result = await self._execute_tool_request(
                    **call,
                    prepared_tool=(
                        resolved[index]
                        if resolved is not None and index < len(resolved)
                        else None
                    ),
                )
                if result:
                    if index + 1 < len(calls):
                        detail = "Skipped because an earlier call ended the turn."
                        for pending in range(index + 1, len(calls)):
                            self.hist_add_tool_result(
                                calls[pending]["tool_name"], detail,
                                _responses_output_item=function_call_output_item(
                                    function_calls[pending].call_id, detail
                                ),
                            )
                        count = len(calls) - index - 1
                        self.context.log.log(
                            type="warning",
                            content=f"Skipped {count} tool call(s) after the turn ended.",
                        )
                    return result
            return None
        if (
            llm_result.builtin_items
            and extract_tools.extract_tool_request(llm_result.response) is None
        ):
            return None
        message = llm_result.response
        if not message and llm_result.reasoning:
            if (
                extract_tools.extract_tool_request(llm_result.reasoning) is not None
                or extract_tools.is_misformatted_tool_request(llm_result.reasoning)
            ):
                message = llm_result.reasoning
        # Plain answers on native/Responses turns are delivered by process_tools
        # (it sees the same text and owns the misformat fallback), so no promotion
        # happens here: providers may also send a real tool call as text.
        # Only native Chat-Completions turns answer as bare text that must become
        # the response tool. Responses turns keep upstream's behaviour (the answer
        # starts as thoughts and the repair extensions decide what to do next).
        # A plain-text answer on a native turn is the answer, in every transport.
        # Deferring it to the Responses repair path made a greeting cost two full
        # model calls: the first answer was logged as a misformat warning and the
        # model was asked again for the same text.
        self._promote_plain_text = bool(
            getattr(self, "_native_chat_tools", False)
            or getattr(self, "_native_responses_turn", False)
        )
        return await self.process_tools(message)

    def _tool_error_response(self, exc: Exception):
        """Repairable tool failure surfaced to the model instead of ending the turn.

        Keep the text short: a formatted traceback in the tool result is noise the
        model cannot act on and it floods the UI log.
        """
        from helpers.tool import Response as ToolResponse

        detail = str(exc).strip() or type(exc).__name__
        message = f"Error: {detail}"
        try:
            limit = int(os.environ.get("A0_REPAIRABLE_TOOL_ERROR_LIMIT", "3") or 3)
        except ValueError:
            limit = 3
        self._repairable_tool_errors = int(getattr(self, "_repairable_tool_errors", 0)) + 1
        if self._repairable_tool_errors >= max(1, limit):
            # Repeated unusable tool calls mean the model cannot make progress;
            # end the turn with a visible message instead of looping forever.
            final = (
                f"Stopped: {self._repairable_tool_errors} consecutive tool calls failed "
                f"on invalid arguments. Last error: {detail}"
            )
            try:
                PrintStyle(font_color="red", padding=True).print(final)
            except Exception:
                pass
            return ToolResponse(message=final, break_loop=True)
        PrintStyle(font_color="red", padding=True).print(message)
        try:
            log = getattr(self.loop_data, "current_tool", None)
            if log is not None and getattr(log, "log", None) is not None:
                log.log.update(content=message)
        except Exception:
            pass
        return ToolResponse(message=message, break_loop=False)

    def _begin_tool_span(self, tool_name: str, tool_args: dict | None = None):
        metrics = getattr(self, "_turn_metrics", None)
        started = time.perf_counter()
        turn_journal.append(
            self._journal_ctx(),
            "tool_start",
            tool=tool_name,
            **_journal_args(tool_args),
        )
        return started, metrics

    def _end_tool_span(
        self, tool_name: str, started: float, metrics, *, error: bool = False,
        tool_args: dict | None = None,
    ):
        duration = round(time.perf_counter() - started, 4)
        turn_journal.append(
            self._journal_ctx(),
            "tool_end",
            tool=tool_name,
            error=error,
            duration_s=duration,
            **_journal_args(tool_args),
        )
        if metrics:
            metrics.tool(
                tool_name,
                duration,
                error=error,
                iteration=getattr(getattr(self, "loop_data", None), "iteration", None),
            )

    async def _execute_tool_request(
        self,
        tool_name: str,
        tool_args: dict,
        message: str,
        raw_tool_name: str = "",
        responses_item_factory: Callable[[Any], dict[str, Any]] | None = None,
        prepared_tool: Any = None,
    ):
        started, metrics = self._begin_tool_span(tool_name, tool_args)
        try:
            result = await self._execute_tool_request_impl(
                tool_name=tool_name,
                tool_args=tool_args,
                message=message,
                raw_tool_name=raw_tool_name,
                responses_item_factory=responses_item_factory,
                prepared_tool=prepared_tool,
            )
        except BaseException:
            # A stop (CancelledError) must close the span too, or the journal
            # keeps the tool open forever and latency stats skew.
            self._end_tool_span(tool_name, started, metrics, error=True, tool_args=tool_args)
            raise
        self._end_tool_span(tool_name, started, metrics, tool_args=tool_args)
        return result

    def _resolve_tool_for_call(
        self,
        tool_name: str,
        tool_args: dict,
        message: str,
    ):
        tool_method = None
        tool = None
        try:
            import helpers.mcp_handler as mcp_helper

            tool = mcp_helper.MCPConfig.get_instance().get_tool(self, tool_name)
        except ImportError:
            PrintStyle(
                background_color="black", font_color="yellow", padding=True
            ).print("MCP helper module not found. Skipping MCP tool lookup.")
        except Exception as e:
            PrintStyle(background_color="black", font_color="red", padding=True).print(
                f"Failed to get MCP tool '{tool_name}': {e}"
            )
        if not tool:
            tool = self.get_tool(
                name=tool_name,
                method=tool_method,
                args=tool_args,
                message=message,
                loop_data=self.loop_data,
            )
        return tool

    async def _run_tool_before(self, tool, tool_name: str, tool_args: dict) -> None:
        self.loop_data.current_tool = tool  # type: ignore
        await self.handle_intervention()
        await tool.before_execution(**tool_args)
        await self.handle_intervention()
        await extension.call_extensions_async(
            "tool_execute_before",
            self,
            tool_args=tool_args or {},
            tool_name=tool_name,
        )

    async def _run_tool_after(
        self,
        tool,
        tool_name: str,
        response,
        responses_item_factory: Callable[[Any], dict[str, Any]] | None = None,
    ) -> None:
        self.loop_data.current_tool = tool  # type: ignore
        try:
            await self.handle_intervention()
            await extension.call_extensions_async(
                "tool_execute_after",
                self,
                response=response,
                tool_name=tool_name,
            )
            if responses_item_factory:
                response.additional = {
                    **(response.additional or {}),
                    "_responses_output_item": responses_item_factory(response),
                }
            await tool.after_execution(response)
            await self.handle_intervention()
        finally:
            self.loop_data.current_tool = None

    async def _execute_tool_request_impl(
        self,
        tool_name: str,
        tool_args: dict,
        message: str,
        raw_tool_name: str = "",
        responses_item_factory: Callable[[Any], dict[str, Any]] | None = None,
        prepared_tool: Any = None,
    ):
        raw_tool_name = raw_tool_name or tool_name
        tool = prepared_tool or self._resolve_tool_for_call(tool_name, tool_args, message)
        if not tool:
            error_detail = (
                f"Tool '{raw_tool_name}' not found or could not be initialized."
            )
            wmsg = self.hist_add_warning(error_detail)
            PrintStyle(font_color="red", padding=True).print(error_detail)
            self.context.log.log(
                type="warning",
                content=error_detail,
                id=wmsg.id,
            )
            return None

        async def _notify_tool_error(exc: Exception, *, repairable: bool) -> None:
            try:
                await extension.call_extensions_async(
                    "tool_execute_error",
                    self,
                    tool_name=tool_name,
                    tool_args=tool_args,
                    exception=exc,
                    repairable=repairable,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        try:
            try:
                await self._run_tool_before(tool, tool_name, tool_args)
            except RepairableException as exc:
                if responses_item_factory is None:
                    raise
                response = self._record_native_admission_failure(
                    tool_name, exc, responses_item_factory
                )
            else:
                try:
                    response = await tool.execute(**tool_args)
                except RepairableException as exc:
                    # The model can correct arguments without losing the turn.
                    await _notify_tool_error(exc, repairable=True)
                    response = self._tool_error_response(exc)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await _notify_tool_error(exc, repairable=False)
                    raise
                await self._run_tool_after(tool, tool_name, response, responses_item_factory)
        finally:
            self.loop_data.current_tool = None
        if response.break_loop:
            self._clear_responses_pending_state()
            message = str(getattr(response, "message", "") or "")
            if not message.strip():
                # Never end a turn with nothing; let the model try again with a
                # real answer. Bounded, or a model stuck emitting empty answers
                # retries forever, one full model call per iteration.
                return self._empty_answer_strike()
            self._empty_answer_strikes = 0
            return message
        return None

    def _record_native_admission_failure(self, tool_name, exc, responses_item_factory):
        # Never run post-execution hooks for an invocation denied before execution.
        from helpers.secrets import get_secrets_manager

        detail = get_secrets_manager(self.context).mask_values(str(exc))
        response = self._tool_error_response(RepairableException(detail))
        self.hist_add_tool_result(
            tool_name, response.message,
            _responses_output_item=responses_item_factory(response),
        )
        return response

    def _empty_answer_strike(self) -> str | None:
        """Count empty answers; on the limit, end the turn with a visible note."""
        strikes = int(getattr(self, "_empty_answer_strikes", 0) or 0) + 1
        self._empty_answer_strikes = strikes
        try:
            limit = max(1, int(os.environ.get("A0_EMPTY_ANSWER_LIMIT", "3") or 3))
        except ValueError:
            limit = 3
        if strikes < limit:
            return None
        self._empty_answer_strikes = 0
        final = (
            f"Stopped after {strikes} empty answers in a row: the model returned "
            "no answer text. Send the message again or rephrase it."
        )
        try:
            self.context.log.log(
                type="response",
                heading=f"icon://chat {self.agent_name}: Responded",
                content=final,
            )
        except Exception:
            pass
        return final

    async def _execute_tool_request_batch(
        self,
        calls: list[dict[str, Any]],
        *,
        prepared_tools: list[Any] | None = None,
    ):
        """Run native function calls concurrently, commit results in model order."""
        tools = prepared_tools or [
            self._resolve_tool_for_call(
                call["tool_name"], call["tool_args"], call["message"]
            )
            for call in calls
        ]
        if any(tool is None for tool in tools):
            # Preserve the sequential warning/unknown-tool behavior.
            for fallback in calls:
                result = await self._execute_tool_request(**fallback)
                if result:
                    return result
            return None
        prepared = list(zip(calls, tools))

        rejected: dict[int, RepairableException] = {}
        for index, (call, tool) in enumerate(prepared):
            try:
                await self._run_tool_before(tool, call["tool_name"], call["tool_args"])
            except RepairableException as exc:
                if not call.get("responses_item_factory"):
                    raise
                rejected[index] = exc
            finally:
                self.loop_data.current_tool = None

        try:
            from helpers import settings as _settings

            limit = int(
                __import__("os").environ.get("A0_MAX_PARALLEL_TOOLS")
                or _settings.get_settings().get("agent_max_parallel_tools", 0)
                or 0
            )
        except Exception:
            limit = 0
        semaphore = asyncio.Semaphore(limit) if limit > 0 else None

        async def run(call: dict[str, Any], tool):
            started, metrics = self._begin_tool_span(call["tool_name"])
            self.loop_data.current_tool = tool  # task-local ContextVar
            try:
                try:
                    if semaphore is None:
                        response = await tool.execute(**call["tool_args"])
                    else:
                        async with semaphore:
                            response = await tool.execute(**call["tool_args"])
                except RepairableException as exc:
                    try:
                        await extension.call_extensions_async(
                            "tool_execute_error",
                            self,
                            tool_name=call["tool_name"],
                            tool_args=call.get("tool_args") or {},
                            exception=exc,
                            repairable=True,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                    response = self._tool_error_response(exc)
            except asyncio.CancelledError:
                self._end_tool_span(call["tool_name"], started, metrics, error=True)
                raise
            except Exception as exc:
                self._end_tool_span(call["tool_name"], started, metrics, error=True)
                try:
                    await extension.call_extensions_async(
                        "tool_execute_error",
                        self,
                        tool_name=call["tool_name"],
                        tool_args=call.get("tool_args") or {},
                        exception=exc,
                        repairable=False,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                raise
            finally:
                self.loop_data.current_tool = None
            self._end_tool_span(call["tool_name"], started, metrics)
            return response

        tasks = [
            asyncio.create_task(run(call, tool))
            for index, (call, tool) in enumerate(prepared)
            if index not in rejected
        ]
        try:
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_EXCEPTION
            ) if tasks else (set(), set())
        except asyncio.CancelledError:
            # User stop: cancel the tools too, or their spans stay open forever
            # and the tasks keep running after the turn is gone.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        intervention = next(
            (
                task.exception()
                for task in done
                if not task.cancelled()
                and isinstance(task.exception(), InterventionException)
            ),
            None,
        )
        if intervention is not None:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self.loop_data.current_tool = None
            raise intervention

        results = await asyncio.gather(*tasks, return_exceptions=True)

        late_intervention = next(
            (
                result
                for result in results
                if isinstance(result, InterventionException)
            ),
            None,
        )
        if late_intervention is not None:
            self.loop_data.current_tool = None
            raise late_intervention

        first_error: BaseException | None = None
        final: str | None = None
        completed = iter(results)
        for index, (call, tool) in enumerate(prepared):
            if index in rejected:
                self.loop_data.current_tool = tool
                try:
                    response = self._record_native_admission_failure(
                        call["tool_name"], rejected[index], call["responses_item_factory"]
                    )
                finally:
                    self.loop_data.current_tool = None
            else:
                response = next(completed)
                if isinstance(response, BaseException):
                    if first_error is None:
                        first_error = response
                    continue
                await self._run_tool_after(
                    tool,
                    call["tool_name"],
                    response,
                    call.get("responses_item_factory"),
                )
            if response.break_loop:
                self._clear_responses_pending_state()
                if str(getattr(response, "message", "") or "").strip():
                    if final is None:
                        final = response.message
                elif final is None:
                    final = self._empty_answer_strike()

        if final is not None:
            return final
        if first_error is not None:
            raise first_error
        return None

    async def _log_response_builtin_items(self, llm_result: LLMResult) -> None:
        for item in llm_result.builtin_items:
            if item.type == "computer_call":
                await self._handle_responses_computer_call(item.data)
                continue
            if item.type == "mcp_approval_request":
                self._handle_responses_mcp_approval_request(item.data)
                continue
            self.context.log.log(
                type="info",
                heading=f"Responses tool item: {item.type}",
                content=json.dumps(item.data, ensure_ascii=False, default=str),
            )

    async def _handle_responses_computer_call(self, item: dict[str, Any]) -> None:
        safety_checks = item.get("pending_safety_checks") or item.get("safety_checks")
        if safety_checks:
            message = (
                "Responses computer_call requested safety-check acknowledgement. "
                "Agent Zero requires explicit user acknowledgement before executing it."
            )
            output_item = {
                "type": "computer_call_output",
                "call_id": str(item.get("call_id") or item.get("id") or ""),
                "output": {"type": "input_text", "text": message},
            }
            self.hist_add_tool_result(
                "computer_call",
                message,
                responses_item=output_item,
            )
            self.context.log.log(type="warning", content=message)
            return

        args = self._computer_call_args(item)
        if not args:
            message = "Responses computer_call action is unsupported by Agent Zero."
            output_item = {
                "type": "computer_call_output",
                "call_id": str(item.get("call_id") or item.get("id") or ""),
                "output": {"type": "input_text", "text": message},
            }
            self.hist_add_tool_result(
                "computer_call",
                message,
                responses_item=output_item,
            )
            self.context.log.log(type="warning", content=message)
            return

        if args.get("action") != "start_session" and not args.get("session_id"):
            session_id = str(
                self.get_data(Agent.DATA_NAME_RESPONSES_COMPUTER_SESSION) or ""
            )
            if session_id:
                args["session_id"] = session_id

        response_item_factory = lambda response: self._computer_call_output_item(
            item,
            response,
        )
        result = await self._execute_tool_request(
            tool_name="computer_use_remote",
            tool_args=args,
            message=json.dumps(item, ensure_ascii=False, default=str),
            raw_tool_name="computer_call",
            responses_item_factory=response_item_factory,
        )
        _ = result

    def _handle_responses_mcp_approval_request(self, item: dict[str, Any]) -> None:
        request_id = str(
            item.get("approval_request_id") or item.get("id") or item.get("call_id") or ""
        )
        message = (
            "Responses MCP approval request received. Agent Zero denied it because "
            "provider-hosted MCP approval requires explicit user approval."
        )
        output_item = {
            "type": "mcp_approval_response",
            "approval_request_id": request_id,
            "approve": False,
        }
        self.hist_add_tool_result(
            "mcp_approval_request",
            message,
            responses_item=output_item,
        )
        self.context.log.log(
            type="warning",
            heading="Responses MCP approval required",
            content=message,
        )

    def _computer_call_args(self, item: dict[str, Any]) -> dict[str, Any]:
        action = item.get("action")
        action_data = dict(action) if isinstance(action, dict) else {}
        action_type = str(
            action_data.get("type")
            or action_data.get("action")
            or item.get("action_type")
            or ""
        ).strip().lower()
        args: dict[str, Any] = {}

        if action_type in {"screenshot", "capture"}:
            args["action"] = "capture"
        elif action_type in {"move", "mousemove"}:
            args.update({"action": "move", "x": action_data.get("x"), "y": action_data.get("y")})
        elif action_type in {"click", "double_click"}:
            args.update(
                {
                    "action": "click",
                    "x": action_data.get("x"),
                    "y": action_data.get("y"),
                    "button": action_data.get("button", "left"),
                    "count": 2 if action_type == "double_click" else action_data.get("count", 1),
                }
            )
        elif action_type == "scroll":
            args.update(
                {
                    "action": "scroll",
                    "dx": action_data.get("dx", action_data.get("scroll_x", 0)),
                    "dy": action_data.get("dy", action_data.get("scroll_y", 0)),
                }
            )
        elif action_type in {"keypress", "key"}:
            args.update(
                {
                    "action": "key",
                    "keys": action_data.get("keys") or action_data.get("key"),
                }
            )
        elif action_type in {"type", "input_text"}:
            args.update({"action": "type", "text": action_data.get("text", "")})
        else:
            return {}

        session_id = item.get("session_id") or action_data.get("session_id")
        if session_id:
            args["session_id"] = session_id
        return args

    def _computer_call_output_item(
        self, source_item: dict[str, Any], response: Any
    ) -> dict[str, Any]:
        output: dict[str, Any] = {
            "type": "input_text",
            "text": str(getattr(response, "message", "") or ""),
        }
        additional = getattr(response, "additional", None)
        raw_content = additional.get("raw_content") if isinstance(additional, dict) else None
        if isinstance(raw_content, list):
            for content in raw_content:
                if not isinstance(content, dict):
                    continue
                if content.get("type") != "image_url":
                    continue
                image_url = content.get("image_url")
                url = image_url.get("url") if isinstance(image_url, dict) else image_url
                if url:
                    output = {"type": "input_image", "image_url": url}
                    break

        session_id_match = re_search_session_id(str(getattr(response, "message", "") or ""))
        if session_id_match:
            self.set_data(Agent.DATA_NAME_RESPONSES_COMPUTER_SESSION, session_id_match)

        return {
            "type": "computer_call_output",
            "call_id": str(source_item.get("call_id") or source_item.get("id") or ""),
            "output": output,
        }

    def _clear_responses_pending_state(self) -> None:
        state = self.get_data(Agent.DATA_NAME_RESPONSES_STATE)
        if isinstance(state, dict):
            state = dict(state)
            state.pop("response_id", None)
            state.pop("previous_response_id", None)
            self.set_data(Agent.DATA_NAME_RESPONSES_STATE, state)

    @extension.extensible
    async def process_tools(self, msg: str):
        # search for tool usage requests in agent message
        tool_request = extract_tools.extract_tool_request(msg)

        raw_tool_name = ""
        tool_args = {}

        # Only validate when extraction produced an object; None means no JSON tool
        # block was found - the misformat warning path below handles that.
        if tool_request is not None:
            try:
                await self.validate_tool_request(tool_request)
                raw_tool_name, tool_args = extract_tools.normalize_tool_request(
                    tool_request
                )
                # Same envelope repair as the native dispatch path: providers may
                # nest the real arguments inside `tool_args`.
                tool_args = unwrap_envelope_arguments(raw_tool_name, tool_args)
            except ValueError:
                tool_request = None  # treat structural validation errors as misformat

        if tool_request is not None:
            tool_name = raw_tool_name  # Initialize tool_name with raw_tool_name
            if tool_name != "response":
                item = self.loop_data.params_temporary.get("log_item_generating")
                if item is not None:
                    kvps = {**(item.kvps or {}), "tool_name": tool_name, "tool_args": tool_args}
                    kvps.pop("step", None)
                    item.update(heading=f"{self.agent_name}: Using {tool_name}", kvps=kvps)
            tool_method = None  # Initialize tool_method

            tool = None  # Initialize tool to None

            # Try getting tool from MCP first
            try:
                import helpers.mcp_handler as mcp_helper

                mcp_tool_candidate = mcp_helper.MCPConfig.get_instance().get_tool(
                    self, tool_name
                )
                if mcp_tool_candidate:
                    tool = mcp_tool_candidate
            except ImportError:
                PrintStyle(
                    background_color="black", font_color="yellow", padding=True
                ).print("MCP helper module not found. Skipping MCP tool lookup.")
            except Exception as e:
                PrintStyle(
                    background_color="black", font_color="red", padding=True
                ).print(f"Failed to get MCP tool '{tool_name}': {e}")

            # Fallback to local get_tool if MCP tool was not found or MCP lookup failed
            if not tool:
                tool = self.get_tool(
                    name=tool_name,
                    method=tool_method,
                    args=tool_args,
                    message=msg,
                    loop_data=self.loop_data,
                )

            if tool:
                tool.args = tool_args
                self.loop_data.current_tool = tool  # type: ignore
                try:
                    await self.handle_intervention()

                    # Call tool hooks for compatibility
                    await tool.before_execution(**tool_args)
                    await self.handle_intervention()

                    # Allow extensions to preprocess tool arguments
                    await extension.call_extensions_async(
                        "tool_execute_before",
                        self,
                        tool_args=tool_args or {},
                        tool_name=tool_name,
                    )

                    response = None
                    started, span_metrics = self._begin_tool_span(tool_name)
                    try:
                        try:
                            response = await tool.execute(**tool_args)
                        except RepairableException as exc:
                            try:
                                await extension.call_extensions_async(
                                    "tool_execute_error",
                                    self,
                                    tool_name=tool_name,
                                    tool_args=tool_args or {},
                                    exception=exc,
                                    repairable=True,
                                )
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                pass
                            response = self._tool_error_response(exc)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            try:
                                await extension.call_extensions_async(
                                    "tool_execute_error",
                                    self,
                                    tool_name=tool_name,
                                    tool_args=tool_args or {},
                                    exception=exc,
                                    repairable=False,
                                )
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                pass
                            raise
                        await self.handle_intervention()

                        # Allow extensions to postprocess tool response
                        await extension.call_extensions_async(
                            "tool_execute_after",
                            self,
                            response=response,
                            tool_name=tool_name,
                        )

                        await tool.after_execution(response)
                        await self.handle_intervention()
                    except BaseException:
                        # BaseException, not Exception: a stop (CancelledError) must
                        # close the span too or the journal keeps it open forever.
                        self._end_tool_span(tool_name, started, span_metrics, error=True)
                        raise
                    self._end_tool_span(tool_name, started, span_metrics)

                    if response.break_loop:
                        return response.message
                finally:
                    self.loop_data.current_tool = None
            else:
                error_detail = (
                    f"Tool '{raw_tool_name}' not found or could not be initialized."
                )
                wmsg = self.hist_add_warning(error_detail)
                PrintStyle(font_color="red", padding=True).print(error_detail)
                self.context.log.log(
                    type="warning", content=error_detail, id=wmsg.id
                )
        else:
            # Native/Responses turns carry the answer as plain text. Deliver it as
            # the response tool here instead of warning about a missing request and
            # paying another model round-trip for the same text.
            if (
                getattr(self, "_promote_plain_text", False)
                and isinstance(msg, str)
                and msg.strip()
                and not extract_tools.is_misformatted_tool_request(msg)
            ):
                answer_text = self._envelope_answer_text(msg) or msg
                return await self._execute_tool_request(
                    tool_name="response",
                    tool_args={"text": answer_text},
                    message=answer_text,
                )
            warning_msg_misformat = self.read_prompt("fw.msg_misformat.md")
            wmsg = self.hist_add_warning(warning_msg_misformat)
            PrintStyle(font_color="red", padding=True).print(warning_msg_misformat)
            self.context.log.log(
                type="warning",
                content="Message misformat, no valid tool request found.",
                id=wmsg.id,
            )

    @staticmethod
    def _envelope_answer_text(message: str) -> str:
        """Extract the intended answer from an A0-style JSON envelope in plain text.

        Models sometimes answer with the envelope itself
        (``{"thoughts": [...], "tool_name": "response", "tool_args": {"text": ...}}``)
        instead of calling the tool. Promoting that verbatim shows raw JSON in the
        answer bubble.
        """
        text = message.strip()
        if not text.startswith("{"):
            return ""
        from helpers import extract_tools

        for root in extract_tools.extract_json_root_strings(text):
            try:
                import json as _json

                payload = _json.loads(root)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            args = payload.get("tool_args", payload.get("args"))
            if isinstance(args, str):
                try:
                    import json as _json

                    args = _json.loads(args)
                except Exception:
                    args = None
            tool_name = payload.get("tool_name") or payload.get("tool")
            if isinstance(args, dict):
                for key in ("text", "message", "response"):
                    value = args.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
            if tool_name in (None, "", "response"):
                thoughts = payload.get("thoughts")
                if isinstance(thoughts, str):
                    return thoughts.strip()
                if isinstance(thoughts, list):
                    joined = "\n\n".join(
                        part for part in thoughts if isinstance(part, str) and part.strip()
                    ).strip()
                    if joined:
                        return joined
        return ""

    @extension.extensible
    async def validate_tool_request(self, tool_request: Any):
        extract_tools.normalize_tool_request(tool_request)




    def _native_tool_step(self, state: dict) -> None:
        """Live "Using <tool>" step while a native call's arguments stream."""
        name = str(state.get("tool_name") or "")
        # The answer tool streams through the response bubble; retitling the step
        # to "Using response" would fight the "Responding..." heading.
        if not name or name == "response":
            return
        preview = str(state.get("tool_args_preview") or "")
        step = str(state.get("step") or f"Using {name}...")
        stamp = (name, step, len(preview) // 48)
        now = time.monotonic()
        last = getattr(self, "_native_preview_state", None)
        if last is not None and last[0] == stamp and now - last[1] < 0.5:
            return
        self._native_preview_state = (stamp, now)
        item = self.loop_data.params_temporary.get("log_item_generating")
        if item is None:
            item = self.context.log.log(
                type="agent",
                heading=f"{self.agent_name}: Using {name}",
            )
            self.loop_data.params_temporary["log_item_generating"] = item
        kvps = {**(item.kvps or {})}
        kvps["step"] = step
        kvps["tool_name"] = name
        if preview:
            kvps["tool_args"] = {"_preview": preview}
        # Commentary already titled this row "Responding...": keep that heading
        # (the prior fix exists so the step never stays on "Calling LLM...") and
        # only publish the live tool progress in the step detail.
        heading_set = bool(self.loop_data.params_temporary.get("_native_heading_set"))
        if name == "parallel_tool_calls":
            label = str(step).replace("Starting ", "Using ").replace(" tools...", " tools")
        else:
            label = f"Using {name}"
        if heading_set:
            item.update(kvps=kvps)
        else:
            item.update(heading=f"{self.agent_name}: {label}", kvps=kvps)

    async def _native_bubble_write(self, text: str) -> None:
        """Render in-progress commentary for a native turn.

        Create-only: empty text never creates a bubble and never clears one that
        already has content — a stream that flips to a text envelope mid-iteration
        used to wipe the bubble and leave an empty "Responding" row. The heading
        marks the bubble as in progress so commentary is not read as the final
        answer; `tools/response.py::after_execution` rewrites it when it lands.
        """
        value = str(text or "")
        if not value.strip():
            return
        try:
            item = get_response_item(self.loop_data)
            if item is None:
                gen_item = self.loop_data.params_temporary.get("log_item_generating")
                item = self.context.log.log(
                    type="response",
                    heading=f"{self.agent_name}: Working…",
                    id=(gen_item.id if gen_item and gen_item.id and not self.loop_data.params_temporary.get("_native_new_segment") else ""),
                )
                set_response_item(self.loop_data, item)
            item.update(content=value, kvps={**(item.kvps or {}), "finished": False})
        except Exception:
            pass

    async def handle_reasoning_stream(self, stream: str):
        await self.handle_intervention()
        await extension.call_extensions_async(
            "reasoning_stream",
            self,
            loop_data=self.loop_data,
            text=stream,
        )

    async def handle_response_stream(self, stream: str):
        await self.handle_intervention()
        try:
            if len(stream) < 25:
                return  # no reason to try
            response = DirtyJson.parse_string(stream)
            if isinstance(response, dict):
                try:
                    tool_name, tool_args = extract_tools.normalize_tool_request(response)
                    response.update(tool_name=tool_name, tool_args=tool_args)
                except ValueError:
                    pass  # Tool fields may still be incomplete.
                await extension.call_extensions_async(
                    "response_stream",
                    self,
                    loop_data=self.loop_data,
                    text=stream,
                    parsed=response,
                )

        except Exception as e:
            pass

    @extension.extensible
    def get_tool(
        self,
        name: str,
        method: str | None,
        args: dict,
        message: str,
        loop_data: LoopData | None,
        **kwargs,
    ):
        from tools.unknown import Unknown
        from helpers.tool import Tool

        classes = []

        # search for tools in agent's folder hierarchy
        paths = subagents.get_paths(self, "tools", name + ".py")

        for path in paths:
            try:
                classes = extract_tools.load_classes_from_file(path, Tool)  # type: ignore[arg-type]
                break
            except Exception:
                continue

        tool_class = classes[0] if classes else Unknown
        tool = tool_class(
            agent=self,
            name=name,
            method=method,
            args=args,
            message=message,
            loop_data=loop_data,
            **kwargs,
        )
        if classes:
            tool._tool_source_path = path
        return tool


def re_search_session_id(text: str) -> str:
    match = re.search(r"session_id=([A-Za-z0-9_.:-]+)", text or "")
    return match.group(1) if match else ""

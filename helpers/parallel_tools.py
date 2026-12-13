from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Literal, TYPE_CHECKING

from helpers import extract_tools
from helpers.tool import coerce_bool
from helpers.defer import DeferredTask, THREAD_BACKGROUND
from helpers.extension import call_extensions_async
from helpers.print_style import PrintStyle

if TYPE_CHECKING:
    from agent import Agent, AgentConfig, AgentContext
    from helpers.log import LogItem


PARALLEL_JOBS_KEY = "_parallel_jobs"
PARALLEL_WORKER_PARENT_CONTEXT_KEY = "_parallel_parent_context_id"
PARALLEL_WORKER_JOB_KEY = "_parallel_job_id"
PARALLEL_WORKER_KIND_KEY = "_parallel_worker_kind"

CHILD_PARENT_CONTEXT_ID_KEY = "parent_context_id"
CHILD_PARENT_AGENT_NUMBER_KEY = "parent_agent_number"
CHILD_PARENT_CONTEXT_KIND_KEY = "parent_context_kind"
CHILD_PARENT_CONTEXT_LABEL_KEY = "parent_context_label"
CHILD_PARALLEL_JOB_ID_KEY = "parallel_job_id"
CHILD_PARALLEL_TOOL_NAME_KEY = "parallel_tool_name"

DEFAULT_MAX_CALLS = 8
DEFAULT_TIMEOUT_SECONDS = 300
POLL_INTERVAL_SECONDS = 0.5
WAIT_POLL_START_SECONDS = 0.01
DEPENDENCY_POLL_SECONDS = 0.02
DISALLOWED_PARALLEL_TOOLS = {
    "document_query",
    "response",
    "goal",
    "input",
    "input_remote",
    "task",
}

# Per-call effect metadata. `read` and `idempotent` calls may run concurrently;
# `write` and `unknown` calls are chained in model order so side-effectful tools
# never auto-parallel. Plugin/MCP tools that are not listed stay `unknown`.
READ_ONLY_TOOLS = frozenset(
    {
        "search_engine",
        "knowledge_tool",
        "skills_tool",
        "vision_load",
        "memory_load",
    }
)
IDEMPOTENT_TOOLS = frozenset({"wait"})
WRITE_TOOLS = frozenset(
    {
        "a2a_chat",
        "behaviour_adjustment",
        "browser",
        "code_execution_remote",
        "code_execution_tool",
        "computer_use_remote",
        "input",
        "input_remote",
        "memory_delete",
        "memory_forget",
        "memory_save",
        "notify_user",
        "office_artifact",
        "response",
        "scheduler",
        "text_editor",
        "text_editor_remote",
    }
)
CONCURRENT_SAFE_SAFETY = frozenset({"read", "idempotent"})

CALL_ID_KEYS = ("id", "call_id")
DEPENDS_ON_KEYS = ("depends_on", "depends")

TERMINAL_STATES = {"success", "error", "cancelled", "timeout"}
JobState = Literal["pending", "running", "success", "error", "cancelled", "timeout"]
JobKind = Literal["tool", "subordinate", "terminal"]
SafetyClass = Literal["read", "idempotent", "write", "unknown"]


@dataclass
class NormalizedToolCall:
    index: int
    tool_name: str
    tool_args: dict[str, Any]
    call_id: str | None = None
    # Raw refs (indices or call ids) until `resolve_parallel_schedule` pins them.
    depends_on: tuple[Any, ...] = ()
    safety: SafetyClass | None = None


@dataclass
class ParallelJob:
    id: str
    parent_context_id: str
    index: int
    tool_name: str
    tool_args: dict[str, Any]
    kind: JobKind
    safety: SafetyClass = "unknown"
    depends_on: tuple[str, ...] = ()
    dependency_states: dict[str, list[JobState]] = field(default_factory=dict, repr=False)
    completion_state: list[JobState] = field(default_factory=lambda: ["pending"], repr=False)
    call_id: str | None = None
    parent_agent: "Agent | None" = field(default=None, repr=False)
    state: JobState = "pending"
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    completed_at: float | None = None
    result: str | None = None
    error: str | None = None
    worker_context_id: str | None = None
    log_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    log_item: "LogItem | None" = field(default=None, repr=False)
    deferred_task: DeferredTask | None = field(default=None, repr=False)
    parent_history: list[tuple[Any, int]] = field(default_factory=list, repr=False)
    # Async task runtime (helpers/task_runtime.py) additions. Cooperative jobs
    # (terminal sessions) cannot be polled from the background loop because the
    # PTY reader is bound to the agent loop, so they carry explicit callables.
    preview: str | None = None
    result_path: str | None = None
    output: str = ""
    poller: Any = field(default=None, repr=False)
    canceller: Any = field(default=None, repr=False)
    sync_canceller: Any = field(default=None, repr=False)
    # One-shot user-visible completion notice; never triggers a model turn.
    announced: bool = False
    # True when this turn already handed the result back to the model.
    delivered: bool = False
    wake_on_completion: bool = False
    wake_notified: bool = False
    wake_lock: Any = field(default_factory=threading.Lock, repr=False)

    def elapsed(self) -> float:
        end = self.completed_at or time.time()
        start = self.started_at or self.created_at
        return max(0.0, end - start)


_CALL_KEYS = ("tool_calls", "calls", "items")
_WRAPPER_KEYS = ("tool_args", "arguments")


def _decode_call_payload(value: Any) -> tuple[Any, int]:
    """Decode a call array that arrived serialized as text.

    Providers sometimes hand the whole payload over as a JSON string, and a long
    one can lose its tail. Strict parse first, then the dirty parser, which
    recovers the leading complete calls instead of throwing the batch away.
    """
    if not isinstance(value, str):
        return value, 0
    text = value.strip()
    if not text:
        return None, 0
    try:
        return json.loads(text), 0
    except Exception:
        pass
    parsed: Any = None
    try:
        from helpers.extract_tools import json_parse_dirty

        parsed = json_parse_dirty(text)
    except Exception:
        parsed = None
    if parsed is None:
        # Last resort: the tolerant parser, which keeps complete array items and
        # closes an object that lost its tail. Without this a truncated payload
        # (the exact failure mode observed live) yielded "no tool_calls" even
        # though every complete call was present in the text.
        try:
            from helpers.dirty_json import DirtyJson

            parsed = DirtyJson.parse_string(text)
        except Exception:
            parsed = None
    if isinstance(parsed, dict):
        for key in _CALL_KEYS:
            if key in parsed:
                return parsed[key], len(text)
    return parsed, len(text)


def salvaged_call_note(recovery_bytes: int, started: int) -> str:
    """Explain a salvaged batch: how much was recovered, and that it was cut.

    A payload that lost its tail yields only the complete leading calls. Starting
    them silently would drop a child the model believes it scheduled, so the tool
    result says so and asks for a split batch instead.
    """
    if not recovery_bytes:
        return ""
    head = f"accepted {started} call(s) for execution"
    hint = f" (payload was {recovery_bytes} bytes)"
    return (
        f"\n\nNote: {head}{hint}; the arguments payload was truncated, so any "
        "calls past that point were not started. Split the batch into smaller "
        "`parallel` calls if you expected more."
    )


def extract_tool_calls(args: dict[str, Any]) -> tuple[Any, int]:
    """Find the child calls in whatever shape the provider produced.

    The documented shape is flat (`{"tool_calls": [...]}`), but providers nest it:
    `{"arguments": "{\"tool_args\": {\"tool_calls\": [...]}}"}`. The agent-level
    unwrapper usually flattens that first, yet a payload whose inner JSON lost its
    tail never reaches it, and the tool then reported "provide tool_calls" while
    the calls were right there, one decode away.
    """
    calls, recovery_bytes = _extract_tool_calls(args, 0)
    return calls, recovery_bytes if isinstance(calls, list) else 0


def _extract_tool_calls(args: Any, depth: int) -> tuple[Any, int]:
    # Bounded only as a runaway guard. Each recursion consumes one string layer, so
    # cycles are impossible and the real terminator is "no wrapper key left".
    # A 3-level cap returned None for a 4-deep payload -- the same failure the
    # unwrap helper had, one path over.
    if depth > 12:
        return None, 0
    if not isinstance(args, dict):
        return _decode_call_payload(args)

    for key in _CALL_KEYS:
        if key in args:
            return _decode_call_payload(args.get(key))

    # Recovery metadata follows only the successful wrapper branch.
    for key in _WRAPPER_KEYS:
        inner, outer_recovery = _decode_call_payload(args.get(key))
        if isinstance(inner, (dict, str)):
            found, inner_recovery = _extract_tool_calls(inner, depth + 1)
            if found is not None:
                return found, inner_recovery or outer_recovery
    return None, 0


def tool_call_arg_hint(args: Any) -> str:
    """Describe the keys a malformed call actually carried, for the model."""
    if isinstance(args, dict):
        keys = list(args.keys())
    else:
        keys = []
    return f"got: {keys}" if keys else "got no arguments"


def normalize_parallel_tool_calls(
    raw_calls: Any,
    *,
    skip_disallowed: list[tuple[int, str, str]] | None = None,
) -> list[NormalizedToolCall]:
    """Validate a `tool_calls` batch.

    ``skip_disallowed`` opts into partial acceptance: a child that cannot run
    inside `parallel` (or is structurally invalid) is recorded in that list as
    ``(index, tool_name, reason)`` and dropped, so its VALID SIBLINGS still run.
    Without it (the default, used by ``tools/task.py``) the first bad child
    raises, which is the historical contract.

    Dropping is never silent: the caller reports each skipped child, because a
    model that believes it scheduled work which never ran is worse than a hard
    error. A kept child that DEPENDS on a dropped one is itself rejected rather
    than run against a dependency that will never exist.
    """
    if isinstance(raw_calls, str):
        try:
            raw_calls = json.loads(raw_calls)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "`tool_calls` must be an array of normal tool-call objects."
            ) from exc
    if not isinstance(raw_calls, list):
        raise ValueError("`tool_calls` must be an array of normal tool-call objects.")
    if not raw_calls:
        raise ValueError("`tool_calls` must contain at least one tool call.")
    if len(raw_calls) > DEFAULT_MAX_CALLS:
        raise ValueError(f"`tool_calls` supports at most {DEFAULT_MAX_CALLS} items.")

    calls: list[NormalizedToolCall] = []
    dropped: set[int] = set()
    dropped_ids: dict[str, int] = {}
    # Integer `depends_on` refs address ORIGINAL positions. Filtering children
    # must not shrink that space, or a survivor's ref to a later original index
    # becomes "out of range" purely because an earlier sibling was skipped.
    original_total = len(raw_calls)
    seen_ids: set[str] = set()
    for index, raw_call in enumerate(raw_calls):
        tool_name = "?"
        if isinstance(raw_call, dict):
            name = raw_call.get("tool_name") or raw_call.get("tool") or raw_call.get("name")
            if isinstance(name, str) and name.strip():
                tool_name = name.strip()
        try:
            call_id = _parse_call_id(raw_call, index)
        except ValueError as exc:
            if skip_disallowed is None:
                raise
            dropped.add(index)
            skip_disallowed.append((index, tool_name, str(exc)))
            continue
        if call_id:
            if call_id in seen_ids:
                raise ValueError(f"Duplicate tool_calls id {call_id!r}; ids must be unique.")
            seen_ids.add(call_id)
        try:
            tool_name, tool_args = extract_tools.normalize_tool_request(raw_call)
            tool_args = dict(tool_args)
            depends_on = _parse_depends_on(raw_call, tool_args, index)
        except ValueError as exc:
            if skip_disallowed is None:
                raise ValueError(
                    f"tool_calls[{index}] is not a valid tool call: {exc}"
                ) from exc
            dropped.add(index)
            if call_id:
                dropped_ids[call_id] = index
            skip_disallowed.append(
                (index, tool_name or "?", f"not a valid tool call: {exc}")
            )
            continue

        try:
            _ensure_parallel_tool_allowed(tool_name, tool_args)
        except ValueError as exc:
            if skip_disallowed is None:
                raise
            dropped.add(index)
            if call_id:
                dropped_ids[call_id] = index
            skip_disallowed.append((index, tool_name, str(exc)))
            continue

        calls.append(
            NormalizedToolCall(
                index=index,
                tool_name=tool_name,
                tool_args=tool_args,
                call_id=call_id,
                depends_on=depends_on,
                safety=tool_safety(tool_name, tool_args),
            )
        )

    while dropped:
        survivors: list[NormalizedToolCall] = []
        changed = False
        for call in calls:
            bad_int = next((ref for ref in call.depends_on if isinstance(ref, int) and ref in dropped), None)
            bad_id = next((ref for ref in call.depends_on if isinstance(ref, str) and ref in dropped_ids), None)
            if bad_int is None and bad_id is None:
                survivors.append(call)
                continue
            where = f"tool_calls[{bad_int}]" if bad_int is not None else f"tool_calls[{dropped_ids[bad_id]}] ({bad_id!r})"
            skip_disallowed.append((call.index, call.tool_name, f"depends on skipped {where}"))
            dropped.add(call.index)
            if call.call_id:
                dropped_ids[call.call_id] = call.index
            changed = True
        calls = survivors
        if not changed:
            break

    return resolve_parallel_schedule(calls, total=original_total)


def tool_safety(tool_name: str, tool_args: dict[str, Any] | None = None) -> SafetyClass:
    """Classify one invocation as read-only, idempotent, side-effectful, or unknown."""
    name = (tool_name or "").strip()
    args = tool_args or {}

    if name in {"text_editor", "text_editor_remote"}:
        action = str(
            args.get("action") or args.get("method") or ""
        ).strip().lower()
        return "read" if action == "read" else "write"

    if name == "call_subordinate":
        target = str(args.get("context_id") or args.get("agent_id") or "").strip()
        if target and not coerce_bool(args.get("reset"), False):
            # Continuing one existing child must not race another call on it.
            return "write"
        return "idempotent"

    if name in READ_ONLY_TOOLS:
        return "read"
    if name in IDEMPOTENT_TOOLS:
        return "idempotent"
    if name in WRITE_TOOLS:
        return "write"
    return "unknown"


def _parse_call_id(raw_call: Any, index: int) -> str | None:
    if not isinstance(raw_call, dict):
        return None
    for key in CALL_ID_KEYS:
        value = raw_call.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        if text.isdigit():
            raise ValueError(
                f"tool_calls[{index}].{key} must be a non-numeric id, got {text!r}."
            )
        return text
    return None


def _parse_depends_on(
    raw_call: Any,
    tool_args: dict[str, Any],
    index: int,
) -> tuple[int | str, ...]:
    raw: Any = None
    for key in DEPENDS_ON_KEYS:
        if isinstance(raw_call, dict) and key in raw_call:
            raw = raw_call.get(key)
            break
    else:
        # Tolerate models that put `depends_on` inside `tool_args`.
        for key in DEPENDS_ON_KEYS:
            if key in tool_args:
                raw = tool_args.pop(key)
                break
    if raw is None or raw == []:
        return ()
    if isinstance(raw, (int, str)) and not isinstance(raw, bool):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ValueError(
            f"tool_calls[{index}].depends_on must be an index, a call id, or an array of them."
        )

    refs: list[int | str] = []
    for item in raw:
        if isinstance(item, bool):
            raise ValueError(
                f"tool_calls[{index}].depends_on entries must be indices or call ids."
            )
        if isinstance(item, int):
            refs.append(item)
            continue
        if isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            refs.append(int(text) if text.lstrip("-").isdigit() else text)
            continue
        raise ValueError(
            f"tool_calls[{index}].depends_on entries must be indices or call ids."
        )
    return tuple(dict.fromkeys(refs))


def _resolve_dependency_ref(
    ref: int | str,
    *,
    index: int,
    ids: dict[str, int],
    total: int,
) -> int:
    if isinstance(ref, int):
        if ref < 0 or ref >= total:
            raise ValueError(
                f"tool_calls[{index}].depends_on references index {ref}, "
                f"but `tool_calls` has {total} item(s) indexed 0-{total - 1}."
            )
        return ref
    target = ids.get(ref)
    if target is None:
        known = ", ".join(sorted(ids)) or "none"
        raise ValueError(
            f"tool_calls[{index}].depends_on references unknown call id {ref!r} "
            f"(known ids: {known})."
        )
    return target


def _find_dependency_cycle(edges: dict[int, set[int]]) -> list[int] | None:
    state: dict[int, int] = {}
    stack: list[int] = []

    def visit(node: int) -> list[int] | None:
        state[node] = 1
        stack.append(node)
        for dep in sorted(edges.get(node, ())):
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                return stack[stack.index(dep) :] + [dep]
            if dep_state == 0:
                found = visit(dep)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for node in sorted(edges):
        if state.get(node, 0) == 0:
            found = visit(node)
            if found:
                return found
    return None


def _depends_transitively(edges: dict[int, set[int]], start: int, target: int) -> bool:
    seen: set[int] = set()
    pending = [start]
    while pending:
        node = pending.pop()
        if node == target:
            return True
        if node in seen:
            continue
        seen.add(node)
        pending.extend(edges.get(node, ()))
    return False


def _describe_cycle(cycle: list[int], calls: list[NormalizedToolCall]) -> str:
    by_index = {call.index: call for call in calls}
    parts = []
    for node in cycle:
        call = by_index.get(node)
        label = f"tool_calls[{node}]"
        if call is not None:
            label += f" ({call.call_id or call.tool_name})"
        parts.append(label)
    return " -> ".join(parts)


def resolve_parallel_schedule(
    calls: list[NormalizedToolCall],
    *,
    implicit_serialize: bool = False,
    total: int | None = None,
) -> list[NormalizedToolCall]:
    """Validate the dependency DAG.

    Explicit `parallel.tool_calls` is the model's declaration of independence,
    so no implicit safety edges are added there. `implicit_serialize=True` is
    reserved for automatic/native batches where the caller did not explicitly
    opt into parallel execution.

    ``total`` is the size of the ORIGINAL batch when children were skipped before
    this call: integer ``depends_on`` refs address original positions, so the
    index space must not shrink to the survivor count.
    """
    if not calls:
        return calls

    original_total = total if isinstance(total, int) and total > 0 else len(calls)
    ordered = sorted(calls, key=lambda call: call.index)
    ids: dict[str, int] = {}
    for call in ordered:
        if not call.call_id:
            continue
        if call.call_id in ids:
            raise ValueError(
                f"Duplicate tool_calls id {call.call_id!r}; ids must be unique."
            )
        ids[call.call_id] = call.index

    indices = {call.index for call in ordered}
    edges: dict[int, set[int]] = {}
    for call in ordered:
        deps: set[int] = set()
        for ref in call.depends_on:
            dep = _resolve_dependency_ref(
                ref, index=call.index, ids=ids, total=original_total
            )
            if dep not in indices:
                raise ValueError(f"tool_calls[{call.index}].depends_on references missing tool_calls[{dep}].")
            if dep == call.index:
                raise ValueError(
                    f"tool_calls[{call.index}] cannot depend on itself."
                )
            deps.add(dep)
        edges[call.index] = deps

    cycle = _find_dependency_cycle(edges)
    if cycle:
        raise ValueError(
            f"`tool_calls` depends_on cycle detected: {_describe_cycle(cycle, ordered)}."
        )

    if implicit_serialize:
        previous_unsafe: int | None = None
        for call in ordered:
            if call.safety is None:
                call.safety = tool_safety(call.tool_name, call.tool_args)
            if call.safety in CONCURRENT_SAFE_SAFETY:
                continue
            node_deps = edges[call.index]
            if (
                previous_unsafe is not None
                and previous_unsafe not in node_deps
                and not _depends_transitively(edges, previous_unsafe, call.index)
            ):
                node_deps.add(previous_unsafe)
            previous_unsafe = call.index

    for call in ordered:
        call.depends_on = tuple(sorted(edges[call.index]))
    return ordered


def _ensure_parallel_tool_allowed(tool_name: str, tool_args: dict[str, Any]) -> None:
    if tool_name == "parallel":
        raise ValueError("`parallel` cannot be nested inside another `parallel` call.")
    if (
        tool_name in {"code_execution_tool", "code_execution_remote"}
        and str(tool_args.get("runtime", "")).strip().lower() in {"output", "reset"}
    ):
        raise ValueError(
            "Use `parallel` with job_ids to await/cancel a running code job; "
            "call session tools sequentially."
        )
    if tool_name in DISALLOWED_PARALLEL_TOOLS:
        raise ValueError(
            f"`{tool_name}` cannot be used inside `parallel`; call it sequentially."
        )


def normalize_job_ids(raw_job_ids: Any) -> list[str]:
    if raw_job_ids is None:
        return []
    if isinstance(raw_job_ids, str):
        return [raw_job_ids]
    if isinstance(raw_job_ids, list):
        return [str(item) for item in raw_job_ids if str(item).strip()]
    raise ValueError("`job_ids` must be a string or an array of strings.")


def coerce_timeout(value: Any) -> int:
    if value in (None, ""):
        return DEFAULT_TIMEOUT_SECONDS
    try:
        timeout = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"`timeout` must be an integer number of seconds, got {value!r}.") from exc
    if timeout <= 0:
        raise ValueError("`timeout` must be greater than 0.")
    return timeout


def _parallel_worker_kind(agent: "Agent | None") -> JobKind | None:
    context = getattr(agent, "context", None)
    if not context:
        return None
    kind = context.get_data(PARALLEL_WORKER_KIND_KEY)
    if kind in {"tool", "subordinate"}:
        return kind
    if context.get_data(PARALLEL_WORKER_JOB_KEY):
        return "tool"
    return None


def is_parallel_worker(agent: "Agent | None") -> bool:
    return _parallel_worker_kind(agent) == "tool"


def get_parallel_worker_job(agent: "Agent") -> ParallelJob | None:
    if not is_parallel_worker(agent):
        return None
    context = agent.context
    parent_context_id = str(context.get_data(PARALLEL_WORKER_PARENT_CONTEXT_KEY) or "")
    job_id = str(context.get_data(PARALLEL_WORKER_JOB_KEY) or "")
    job = _get_job(parent_context_id, job_id)
    return job if job and job.kind == "tool" else None


def queue_parallel_parent_history(
    agent: "Agent",
    *,
    content: Any,
    tokens: int = 0,
) -> bool:
    job = get_parallel_worker_job(agent)
    if not job:
        return False
    job.parent_history.append((content, tokens))
    return True


def _jobs_for_context(context: "AgentContext") -> dict[str, ParallelJob]:
    jobs = context.get_data(PARALLEL_JOBS_KEY)
    if not isinstance(jobs, dict):
        jobs = {}
        context.set_data(PARALLEL_JOBS_KEY, jobs)
    return jobs


def _get_job(parent_context_id: str, job_id: str) -> ParallelJob | None:
    from agent import AgentContext

    context = AgentContext.use(parent_context_id)
    if not context:
        return None
    job = _jobs_for_context(context).get(job_id)
    return job if isinstance(job, ParallelJob) else None


def new_job_id(tool_name: str = "", prefix: str | None = None) -> str:
    base = "".join(ch for ch in (prefix or tool_name) if ch.isalnum())[:12] or "job"
    return f"{base}-{uuid.uuid4().hex[:8]}"


def _new_job_id(tool_name: str) -> str:
    return new_job_id(tool_name)


async def start_parallel_jobs(
    agent: "Agent",
    calls: list[NormalizedToolCall],
    *,
    id_prefix: str | None = None,
) -> list[ParallelJob]:
    for call in calls:
        _ensure_parallel_tool_allowed(call.tool_name, call.tool_args)
    resolved_calls = resolve_parallel_schedule(calls, total=max((call.index for call in calls), default=-1) + 1)
    jobs: list[ParallelJob] = []
    context = agent.context
    job_store = _jobs_for_context(context)
    index_to_job_id: dict[int, str] = {
        call.index: new_job_id(call.tool_name, prefix=id_prefix)
        for call in resolved_calls
    }

    completion_states: dict[str, list[JobState]] = {
        job_id: ["pending"] for job_id in index_to_job_id.values()
    }
    for call in resolved_calls:
        kind: JobKind = "subordinate" if call.tool_name == "call_subordinate" else "tool"
        depends_on = tuple(index_to_job_id[dep] for dep in call.depends_on)
        job = ParallelJob(
            id=index_to_job_id[call.index],
            parent_context_id=context.id,
            index=call.index,
            tool_name=call.tool_name,
            tool_args=call.tool_args,
            kind=kind,
            safety=call.safety or tool_safety(call.tool_name, call.tool_args),
            depends_on=depends_on,
            dependency_states={dep: completion_states[dep] for dep in depends_on},
            completion_state=completion_states[index_to_job_id[call.index]],
            call_id=call.call_id,
            parent_agent=agent,
        )
        job_store[job.id] = job
        jobs.append(job)
        _log_parallel_child_started(agent, job)

        try:
            if not job.depends_on:
                job.state = "running"
                job.started_at = time.time()
            task = DeferredTask(thread_name=THREAD_BACKGROUND)
            job.deferred_task = task
            # ONLY subordinates register as children of the turn's task.
            # `DeferredTask._on_task_done` calls `kill_children()` on ANY parent
            # completion, so registering every kind killed `wait:false` background
            # jobs the moment their spawning turn ended (verified: job cancelled
            # mid-flight at turn end). A user Stop is a different path and is
            # handled by `cancel_context_tasks_sync`, which walks the job store
            # directly; `AgentContext.reset()` calls it.
            if _parallel_worker_kind(agent) == "subordinate" and context.task:
                context.task.add_child_task(task)
            task.start_task(_run_parallel_job, context.id, job.id)
        except Exception as exc:
            _finish_job(job, "error", error=str(exc))

    return jobs


async def await_parallel_jobs(
    agent: "Agent",
    job_ids: list[str],
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    *,
    collect: bool = True,
    wait: bool = True,
) -> list[dict[str, Any]]:
    if not job_ids:
        raise ValueError("No `job_ids` were provided to await.")

    deadline = time.time() + timeout
    wait_timed_out_job_ids: set[str] = set()
    interval = WAIT_POLL_START_SECONDS
    while True:
        # These results are returned by this call, so no "collect it" notices.
        await refresh_parallel_jobs(agent, announce=False)
        jobs = [_jobs_for_context(agent.context).get(job_id) for job_id in job_ids]
        missing = [job_id for job_id, job in zip(job_ids, jobs) if job is None]
        if missing:
            raise ValueError(f"Unknown parallel job id(s): {', '.join(missing)}")

        active = [job for job in jobs if job and job.state not in TERMINAL_STATES]
        if not wait or not active:
            break

        if time.time() >= deadline:
            wait_timed_out_job_ids = {job.id for job in active}
            break

        # Tight first polls keep short jobs snappy; back off to cap idle CPU.
        await asyncio.sleep(interval)
        interval = min(interval * 1.5, POLL_INTERVAL_SECONDS)

    for job_id in job_ids:
        job = _jobs_for_context(agent.context).get(job_id)
        if job is not None and job.state in TERMINAL_STATES:
            from helpers.task_runtime import mark_job_delivered
            mark_job_delivered(agent.context, job)

    snapshots = []
    for job_id in job_ids:
        job = _jobs_for_context(agent.context).get(job_id)
        if job:
            snapshot = _job_snapshot(job, include_result=True)
            if job.id in wait_timed_out_job_ids and job.state not in TERMINAL_STATES:
                snapshot["wait_timed_out"] = True
            snapshots.append(snapshot)

    if collect:
        await collect_parallel_jobs(agent, job_ids)

    return snapshots


async def cancel_parallel_jobs(agent: "Agent", job_ids: list[str]) -> list[dict[str, Any]]:
    if not job_ids:
        raise ValueError("No `job_ids` were provided to cancel.")

    await refresh_parallel_jobs(agent)
    snapshots = []
    for job_id in job_ids:
        job = _jobs_for_context(agent.context).get(job_id)
        if not job:
            raise ValueError(f"Unknown parallel job id: {job_id}")
        await _cancel_job(job)
        snapshots.append(_job_snapshot(job, include_result=True))
        from helpers.task_runtime import mark_job_delivered
        mark_job_delivered(agent.context, job)
        await cleanup_parallel_job(agent, job)
        _jobs_for_context(agent.context).pop(job_id, None)
    return snapshots


async def refresh_parallel_jobs(agent: "Agent", *, announce: bool = True) -> list[ParallelJob]:
    jobs = list(_jobs_for_context(agent.context).values())
    for job in jobs:
        if job.state in TERMINAL_STATES:
            continue
        task = job.deferred_task
        if not task:
            # Cooperative jobs (terminal sessions) cannot run on the background
            # loop, so their poller is driven from whoever refreshes the store.
            poller = job.poller
            if callable(poller):
                try:
                    await poller(job)
                except asyncio.CancelledError:
                    _finish_job(job, "cancelled", error="Parallel job was cancelled.")
                    raise
                except Exception as exc:  # noqa: BLE001 - surfaced in the record
                    _finish_job(job, "error", error=str(exc))
            continue
        if task.is_ready():
            try:
                await task.result()
            except asyncio.CancelledError:
                _finish_job(job, "cancelled", error="Parallel job was cancelled.")
                # Re-raise: `task.result()` runs via `run_in_executor`, so a Stop
                # during a parallel wait lands here. Swallowing it let the monologue
                # continue after the user pressed Stop (the poller branch above
                # already re-raises for the same reason).
                raise
            except Exception as exc:
                _finish_job(job, "error", error=str(exc))
        elif task.is_alive():
            if job.state == "pending" and job.depends_on:
                # Still waiting on its dependency gate; not started yet.
                continue
            job.state = "running"
            if job.started_at is None:
                job.started_at = time.time()
    if announce:
        _announce_finished_jobs(agent, jobs)
    return jobs


def _tracked_subagent(job: ParallelJob) -> bool:
    child_id = str(getattr(job, "worker_context_id", "") or "")
    if not child_id:
        return False
    try:
        from usr.plugins.a0_subagents.helpers import store

        return child_id in store.load()
    except Exception:
        return False


def _announce_finished_jobs(agent: "Agent", jobs: list[ParallelJob]) -> None:
    """Log each newly finished job once so the user sees it without a model turn.

    Announcement is deliberately passive: it never starts an LLM turn and never
    consumes the result, so ``collect``/``await`` keep their exactly-once
    semantics. The model still learns about finished work through the prompt
    extras on its next existing turn.
    """
    for job in jobs:
        if job.announced or job.state not in TERMINAL_STATES:
            continue
        job.announced = True
        # Results already went back to the model in this turn: a log row would
        # only add 1 item per parallel child (234 rows in one real chat).
        if job.state == "cancelled" or job.delivered:
            continue
        # Registered subagents are announced by their batch digest (one message
        # for the whole fan-out); a per-job util row here would duplicate it.
        if _tracked_subagent(job):
            continue
        try:
            agent.context.log.log(
                type="util",
                heading=f"Background task {job.id} finished: {job.state}",
                content=(
                    f"{job.tool_name} ran for {job.elapsed():.1f}s."
                    + (f" Error: {job.error}" if job.error else "")
                    + (
                        ""
                        if job.delivered
                        else f' Collect it with the `task` tool (`action: "collect"`, `task_ids: ["{job.id}"]`).'
                    )
                ),
            )
        except Exception:
            pass


async def cleanup_parallel_job(agent: "Agent", job: ParallelJob) -> None:
    if job.deferred_task and job.deferred_task.is_alive():
        job.deferred_task.kill()
    # Direct workers remove their context in finally on their own event loop.


async def collect_parallel_jobs(
    agent: "Agent",
    job_ids: list[str],
    *,
    promote_parent_history: bool = False,
) -> None:
    jobs = _jobs_for_context(agent.context)
    for job_id in dict.fromkeys(job_ids):
        job = jobs.get(job_id)
        if not job or job.state not in TERMINAL_STATES:
            continue
        if promote_parent_history:
            for content, tokens in job.parent_history:
                agent.hist_add_message(False, content=content, tokens=tokens)
            job.parent_history.clear()
        from helpers.task_runtime import mark_job_delivered
        mark_job_delivered(agent.context, job)
        await cleanup_parallel_job(agent, job)
        jobs.pop(job_id, None)


async def build_parallel_jobs_extras(agent: "Agent") -> str:
    await refresh_parallel_jobs(agent)
    jobs = [
        job
        for job in _jobs_for_context(agent.context).values()
        if isinstance(job, ParallelJob) and job.state not in {"cancelled", "timeout"}
    ]
    if not jobs:
        return ""

    active = [job for job in jobs if job.state not in TERMINAL_STATES]
    ready = [job for job in jobs if job.state in TERMINAL_STATES]
    if not active and not ready:
        return ""

    lines = ["parallel jobs:"]
    if active:
        lines.append("running:")
        for job in active:
            if job.state == "pending" and job.depends_on:
                lines.append(
                    f"- {job.id}: {job.tool_name} [pending], waiting on "
                    f"{', '.join(job.depends_on)}"
                )
                continue
            lines.append(
                f"- {job.id}: {job.tool_name} [{job.state}], running for {job.elapsed():.1f}s"
            )
    if ready:
        lines.append("finished and ready to collect with `task` (`action: \"collect\"`):")
        for job in ready:
            lines.append(
                f"- {job.id}: {job.tool_name} [{job.state}], duration {job.elapsed():.1f}s"
            )
    lines.append(
        "call the `task` tool to await/collect/cancel these tasks, or `parallel` with `job_ids`."
    )
    return "\n".join(lines)


def format_started_jobs(jobs: list[ParallelJob]) -> str:
    payload = {
        "status": "started",
        "jobs": [_job_snapshot(job, include_result=False) for job in jobs],
        "instruction": "Use the parallel tool with job_ids to await or cancel these background jobs.",
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def format_parallel_results(results: list[dict[str, Any]]) -> str:
    states = [result.get("state") for result in results]
    has_active_jobs = any(state not in TERMINAL_STATES for state in states)
    wait_timed_out = any(result.get("wait_timed_out") for result in results)
    if has_active_jobs:
        status = "waiting" if wait_timed_out else "running"
    elif states and all(state == "success" for state in states):
        status = "success"
    elif states and all(state == "cancelled" for state in states):
        status = "cancelled"
    elif any(state == "success" for state in states):
        status = "partial"
    else:
        status = "error"

    payload = {
        "status": status,
        "jobs": results,
    }
    if wait_timed_out:
        payload["wait_timeout"] = True
    if has_active_jobs:
        payload["instruction"] = (
            "Some jobs are still running. Call `parallel` with `action: \"await\"` "
            "and the listed `job_ids` to wait again, or `action: \"cancel\"` to stop them."
        )
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


async def _wait_for_dependencies(
    parent_context_id: str,
    job: ParallelJob,
) -> tuple[JobState, str] | None:
    """Block until every dependency is terminal.

    Returns `(state, error)` when the job must not run, else `None`.
    """
    while job.depends_on:
        states: dict[str, JobState] = {}
        for dep_id in job.depends_on:
            shared_state = job.dependency_states.get(dep_id)
            if shared_state is not None:
                states[dep_id] = shared_state[0]
                continue
            dep = _get_job(parent_context_id, dep_id)
            if dep is None:
                return (
                    "error",
                    f"Dependency job {dep_id} was collected before it finished.",
                )
            states[dep_id] = dep.state

        pending = [dep_id for dep_id, state in states.items() if state not in TERMINAL_STATES]
        if pending:
            await asyncio.sleep(DEPENDENCY_POLL_SECONDS)
            continue

        for dep_id, state in states.items():
            if state == "success":
                continue
            if state == "cancelled":
                return ("cancelled", f"Dependency job {dep_id} was cancelled.")
            return (
                "error",
                f"Dependency job {dep_id} ended with state '{state}'; "
                "this call was not started.",
            )
        return None
    return None


async def _run_parallel_job(parent_context_id: str, job_id: str) -> None:
    job = _get_job(parent_context_id, job_id)
    if not job:
        return
    try:
        try:
            blocked = await _wait_for_dependencies(parent_context_id, job)
        finally:
            job.dependency_states.clear()
        if blocked:
            state, error = blocked
            _finish_job(job, state, error=error)
            return
        job.state = "running"
        if job.started_at is None:
            job.started_at = time.time()
        if job.kind == "subordinate":
            result = await _run_subordinate_context_job(parent_context_id, job)
        else:
            result = await _run_direct_tool_job(parent_context_id, job)
        _finish_job(job, "success", result=result)
    except asyncio.CancelledError:
        _finish_job(job, "cancelled", error="Parallel job was cancelled.")
        raise
    except Exception as exc:
        _finish_job(job, "error", error=str(exc))
        PrintStyle.error(f"Parallel job {job.id} failed: {exc}")
    finally:
        if job.wake_on_completion:
            from helpers.task_runtime import notify_job_completion
            notify_job_completion(job)


async def _run_subordinate_context_job(parent_context_id: str, job: ParallelJob) -> str:
    from agent import AgentContext
    from helpers.tool_policy import ensure_tool_allowed
    from tools.call_subordinate import get_or_create_subordinate, run_subordinate

    parent_context = AgentContext.use(parent_context_id)
    if not parent_context:
        raise ValueError("Parent context not found.")
    parent_agent = job.parent_agent or parent_context.agent0
    ensure_tool_allowed(parent_agent, "call_subordinate")

    args = job.tool_args
    message = str(args.get("message") or "").strip()
    if not message:
        raise ValueError("call_subordinate requires `tool_args.message`.")

    context_id = str(args.get("context_id") or args.get("agent_id") or "").strip()
    reset = args.get("reset", False)
    slot = (
        job.id
        if coerce_bool(reset, False) and not context_id
        else "default"
    )
    attachments = args.get("attachments") if isinstance(args.get("attachments"), list) else []
    subordinate = get_or_create_subordinate(
        parent_agent,
        profile=str(args.get("profile") or args.get("agent_profile") or ""),
        reset=reset,
        context_id=context_id,
        name=str(args.get("name") or ""),
        message=message,
        slot=slot,
    )
    worker_context = subordinate.context
    job.worker_context_id = worker_context.id
    if job.deferred_task:
        worker_context.task = job.deferred_task

    worker_context.set_data(PARALLEL_WORKER_PARENT_CONTEXT_KEY, parent_context.id)
    worker_context.set_data(PARALLEL_WORKER_JOB_KEY, job.id)
    worker_context.set_data(PARALLEL_WORKER_KIND_KEY, job.kind)
    worker_context.set_output_data(CHILD_PARALLEL_JOB_ID_KEY, job.id)
    worker_context.set_output_data(CHILD_PARALLEL_TOOL_NAME_KEY, job.tool_name)
    return await run_subordinate(parent_agent, subordinate, message, attachments)


async def _run_direct_tool_job(parent_context_id: str, job: ParallelJob) -> str:
    from agent import AgentContext, AgentContextType, LoopData

    parent_context = AgentContext.use(parent_context_id)
    if not parent_context:
        raise ValueError("Parent context not found.")

    worker_context: AgentContext | None = None
    try:
        worker_context = AgentContext(
            config=_clone_config(parent_context.config),
            name=f"parallel:{job.tool_name}",
            type=AgentContextType.BACKGROUND,
        )
        worker_context.set_data(PARALLEL_WORKER_PARENT_CONTEXT_KEY, parent_context_id)
        worker_context.set_data(PARALLEL_WORKER_JOB_KEY, job.id)
        worker_context.set_data(PARALLEL_WORKER_KIND_KEY, job.kind)
        worker_context.set_data(
            "chat_model_override",
            parent_context.get_data("chat_model_override"),
        )
        job.worker_context_id = worker_context.id
        _copy_project(parent_context, worker_context)

        worker_agent = worker_context.agent0
        worker_agent.last_user_message = parent_context.agent0.last_user_message
        worker_agent.loop_data = LoopData()
        return await execute_tool_call(
            worker_agent,
            job.tool_name,
            job.tool_args,
            log_item=job.log_item,
        )
    finally:
        if worker_context:
            await _remove_context(worker_context.id, job=job)


async def execute_tool_call(
    agent: "Agent",
    tool_name: str,
    tool_args: dict[str, Any],
    *,
    log_item: "LogItem | None" = None,
) -> str:
    _ensure_parallel_tool_allowed(tool_name, tool_args)

    tool = _resolve_parallel_tool(agent, tool_name, tool_args, strict=True)
    if not tool:
        raise ValueError(f"Tool '{tool_name}' not found or could not be initialized.")

    original_get_log_object = None
    if log_item is not None:
        original_get_log_object = tool.get_log_object
        tool.get_log_object = lambda: log_item

    agent.loop_data.current_tool = tool
    try:
        await agent.handle_intervention()
        await tool.before_execution(**tool_args)
        await agent.handle_intervention()
        await call_extensions_async(
            "tool_execute_before",
            agent,
            tool_args=tool_args or {},
            tool_name=tool_name,
        )
        try:
            response = await tool.execute(**tool_args)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            try:
                from helpers.errors import RepairableException

                is_repairable = isinstance(exc, RepairableException)
            except Exception:
                is_repairable = False
            try:
                await call_extensions_async(
                    "tool_execute_error",
                    agent,
                    tool_name=tool_name,
                    tool_args=tool_args or {},
                    exception=exc,
                    repairable=is_repairable,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            raise
        await agent.handle_intervention()
        await call_extensions_async(
            "tool_execute_after",
            agent,
            response=response,
            tool_name=tool_name,
        )
        await tool.after_execution(response)
        await agent.handle_intervention()
        return response.message
    finally:
        if original_get_log_object is not None:
            tool.get_log_object = original_get_log_object
        agent.loop_data.current_tool = None


def _resolve_parallel_tool(
    agent: "Agent",
    tool_name: str,
    tool_args: dict[str, Any],
    *,
    strict: bool = False,
):
    message = json.dumps({"tool_name": tool_name, "tool_args": tool_args})

    tool = None
    try:
        import helpers.mcp_handler as mcp_helper

        tool = mcp_helper.MCPConfig.get_instance().get_tool(agent, tool_name)
    except ImportError:
        tool = None
    except Exception as exc:
        if strict:
            raise
        PrintStyle.warning(f"Failed to initialize MCP tool '{tool_name}' for parallel job: {exc}")

    if not tool:
        get_tool = getattr(agent, "get_tool", None)
        if not callable(get_tool):
            if strict:
                raise ValueError(f"Tool '{tool_name}' not found or could not be initialized.")
            return None
        try:
            tool = get_tool(
                name=tool_name,
                method=None,
                args=tool_args,
                message=message,
                loop_data=getattr(agent, "loop_data", None),
            )
        except Exception as exc:
            if strict:
                raise
            PrintStyle.warning(f"Failed to initialize tool '{tool_name}' for parallel job: {exc}")
            tool = None

    if not tool:
        return None

    try:
        tool.args = tool_args
    except Exception:
        pass

    return tool


async def _cancel_job(
    job: ParallelJob,
    *,
    state: JobState = "cancelled",
    message: str = "Parallel job was cancelled.",
) -> None:
    # Run the job's cooperative canceller BEFORE killing the task. Without this
    # a `parallel` cancel (tools/parallel.py -> cancel_parallel_jobs -> here)
    # left the tool's PTY / thread running even though the job reported
    # "cancelled". `task_runtime._cancel` already does this correctly and is the
    # model followed here.
    canceller = getattr(job, "canceller", None)
    if callable(canceller):
        try:
            await canceller(job)
        except Exception as exc:  # noqa: BLE001 - cancel must not mask state
            job.error = job.error or f"Cancel failed: {exc}"
    sync_canceller = getattr(job, "sync_canceller", None)
    if callable(sync_canceller):
        try:
            sync_canceller(job)
        except Exception as exc:  # noqa: BLE001
            job.error = job.error or f"Cancel failed: {exc}"
    if job.deferred_task and job.deferred_task.is_alive():
        job.deferred_task.kill()
    _finish_job(job, state, error=message)


def _finish_job(
    job: ParallelJob,
    state: JobState,
    *,
    result: str | None = None,
    error: str | None = None,
) -> None:
    # A settled job must not be overwritten. Two writers exist: the runner
    # (lines ~1106-1120) and `refresh_parallel_jobs` (the poller path). A late
    # cancel landing after the runner stored a real result used to replace that
    # result with "cancelled" and re-stamp `completed_at`.
    if job.state in TERMINAL_STATES:
        return
    job.dependency_states.clear()
    job.state = state
    job.completion_state[0] = state
    job.completed_at = time.time()
    if job.started_at is None:
        job.started_at = job.created_at
    if result is not None:
        job.result = result
    if error is not None:
        job.error = error
    _update_parallel_child_log(job)


async def _remove_context(
    context_id: str | None, *, job: "ParallelJob | None" = None
) -> None:
    """Tear a worker context down, stopping its job cooperatively first.

    The job record lives on the PARENT context's store, so
    `AgentContext.remove`/`cancel_context_tasks_sync` (which walk the *worker's*
    own store, empty) never cancelled it. The worker chat was deleted while a
    cooperative tool -- a terminal PTY above all -- could still be live.
    """
    if not context_id:
        return
    from agent import AgentContext
    from helpers import persist_chat

    if job is not None:
        for attr in ("canceller", "sync_canceller"):
            fn = getattr(job, attr, None)
            if not callable(fn):
                continue
            try:
                result = fn(job)
                if hasattr(result, "__await__"):
                    await result
            except Exception:
                pass

    # `use()` switches THIS THREAD's current context to the worker and never
    # restores it, so every parallel direct-tool job left the caller with no
    # current context (or a dead one) while its real chat was still active --
    # anything resolving `AgentContext.current()` afterwards (secrets masking,
    # plugin lookups) silently targeted the wrong context.
    previous_id = ""
    try:
        current = AgentContext.current()
        previous_id = getattr(current, "id", "") if current else ""
    except Exception:
        previous_id = ""
    context = AgentContext.use(context_id)
    if context and AgentContext.get(context_id) is context:
        try:
            context.reset()
        except Exception:
            pass
    persist_chat.delete_chat(context_id, expected_context=context)
    if previous_id and previous_id != context_id:
        try:
            AgentContext.set_current(previous_id)
        except Exception:
            pass


def _log_parallel_child_started(agent: "Agent", job: ParallelJob) -> None:
    if job.kind == "subordinate":
        job.log_item = agent.context.log.log(
            type="subagent",
            heading="icon://communication Calling Subordinate Agent",
            content="",
            kvps=job.tool_args,
            id=job.log_id,
        )
        return

    tool = _resolve_parallel_tool(agent, job.tool_name, job.tool_args)
    if tool is not None:
        try:
            job.log_item = tool.get_log_object()
            if job.log_item is not None:
                return
        except Exception as exc:
            PrintStyle.warning(
                f"Failed to derive parallel child log for {job.tool_name}: {exc}"
            )

    heading = f"icon://construction Using tool '{job.tool_name}'"
    job.log_item = agent.context.log.log(
        type="tool",
        heading=heading,
        content="",
        kvps=job.tool_args,
        id=job.log_id,
        _tool_name=job.tool_name,
    )


def _update_parallel_child_log(job: ParallelJob) -> None:
    if not job.log_item or job.log_item.content:
        return  # streamed or tool-written content is user-visible; never replace it
    if job.state == "success":
        content = job.result if job.result else "(completed without textual output)"
    else:
        content = f"Error: {job.error or job.state}"
    try:
        job.log_item.update(content=content)
    except Exception:
        pass


def _job_snapshot(job: ParallelJob, *, include_result: bool) -> dict[str, Any]:
    data: dict[str, Any] = {
        "job_id": job.id,
        "tool_name": job.tool_name,
        "state": job.state,
        "duration_seconds": round(job.elapsed(), 3),
        "safety": job.safety,
    }
    if job.call_id:
        data["call_id"] = job.call_id
    if job.depends_on:
        data["depends_on"] = list(job.depends_on)
    if job.worker_context_id:
        data["context_id"] = job.worker_context_id
    if include_result:
        if job.result is not None:
            data["result"] = job.result
        if job.error is not None:
            data["error"] = job.error
    return data


def _clone_config(config: "AgentConfig") -> "AgentConfig":
    try:
        import copy as _copy

        # `dict(...)` is one level deep: a nested value mutated by a worker was
        # visible to the parent. Latent today (nothing mutates `additional`),
        # but a worker must never be able to reach into the parent's config.
        return replace(
            config,
            knowledge_subdirs=list(config.knowledge_subdirs),
            additional=_copy.deepcopy(dict(config.additional)),
        )
    except Exception:
        return config


def _copy_project(parent_context: "AgentContext", worker_context: "AgentContext") -> None:
    try:
        from helpers import projects

        project_name = projects.get_context_project_name(parent_context)
        if project_name:
            projects.activate_project(worker_context.id, project_name, mark_dirty=False)
    except Exception:
        pass

"""Stable plugin-facing status step API for Agent Zero.

Provides a collapsible process-step lifecycle for plugins, tools, and background
tasks (such as diagnostic scans, verification, memory indexing, or compaction).
Emits standard log items (defaulting to type="util") compatible with the WebUI
collapsible process group and mobile connector event bridge.

Guarantees & Invariants:
- Host lifecycle registry: all active status steps are registered with the host.
  If a turn ends, stops, times out, or fails—even if created outside a context
  manager—the host automatically finalizes remaining steps with cancellation or
  failure so spinners never hang and finished state is guaranteed.
- Turn-scoped binding: when created with an active Agent turn, updates and completion
  are strictly bounded to that turn. Late callbacks occurring after the turn completes
  or after a new turn begins are safely suppressed.
- Context lifecycle check: suppresses mutations if the context has been removed from
  AgentContext or if the log GUID changed (e.g., after chat reset).
- Immutable terminal state: terminal flags (`finished=True`, `status="completed"|"failed"|"cancelled"`)
  cannot be overridden or reverted by caller-supplied `kvps` or `kwargs`.
- Process group classification: `util` steps during an active turn join the turn's
  collapsible process group. By WebUI `message-window` design, post-response `util` items
  remain standalone so they cannot reopen or corrupt a completed process group; callers
  needing standalone post-turn status should pass `type="info"` or `type="progress"`.
- Clean cancellation: `asyncio.CancelledError` sets `status="cancelled"` and
  `finished=True` without swallowing the cancellation exception.
"""
from __future__ import annotations

import asyncio
import threading
from typing import Any, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from agent import Agent, AgentContext
    from helpers.log import LogItem


_ACTIVE_STEPS_LOCK = threading.RLock()
_ACTIVE_STEPS_BY_CONTEXT: dict[str, set["StatusStep"]] = {}


def register_active_step(step: "StatusStep") -> None:
    if not step.context or not getattr(step.context, "id", None):
        return
    with _ACTIVE_STEPS_LOCK:
        steps = _ACTIVE_STEPS_BY_CONTEXT.setdefault(step.context.id, set())
        steps.add(step)


def deregister_active_step(step: "StatusStep") -> None:
    if not step.context or not getattr(step.context, "id", None):
        return
    with _ACTIVE_STEPS_LOCK:
        steps = _ACTIVE_STEPS_BY_CONTEXT.get(step.context.id)
        if steps:
            steps.discard(step)
            if not steps:
                _ACTIVE_STEPS_BY_CONTEXT.pop(step.context.id, None)


def emit_step(
    context: "AgentContext",
    heading: str,
    content: str = "",
    kvps: Optional[dict[str, Any]] = None,
    type: str = "info",
) -> Optional["LogItem"]:
    """Log one already-finished, visible process step.

    ``StatusStep`` is the right tool while a turn is running, but it is the wrong
    tool at ``monologue_end``: the turn is already finished there, so
    ``_is_active()`` answers False and ``complete()`` silently discards the final
    state (verified: kvps stayed ``finished: False``, content never updated).
    ``bind_to_turn=False`` does not help either - the context/turn guards run
    first.

    Plugins that do real work at the end of a turn (memory distillation, LCM turn
    nodes, turn digests, skill evidence) therefore had no way to show that work:
    the step either spun forever or never appeared. This writes the item directly
    with a terminal ``finished`` flag so it renders as a normal process entry.

    ``type`` defaults to ``info`` because ``util`` items after a root response are
    deliberately kept standalone by the WebUI message window and are not shown as
    steps.
    """
    if not context or not getattr(context, "log", None):
        return None
    final_kvps = dict(kvps or {})
    final_kvps["finished"] = True
    final_kvps.setdefault("status", "completed")
    try:
        return context.log.log(
            type=type if type in ("info", "progress", "util") else "info",
            heading=heading,
            content=content,
            kvps=final_kvps,
        )
    except Exception:
        return None


def finalize_status_steps_for_context(context: "AgentContext", status: str = "stopped") -> list["StatusStep"]:
    """Finalize all remaining uncompleted steps for a context on stop/reset."""
    if not context or not getattr(context, "id", None):
        return []
    with _ACTIVE_STEPS_LOCK:
        steps = list(_ACTIVE_STEPS_BY_CONTEXT.pop(context.id, set()))

    for step in steps:
        if not step.is_finished:
            step._force_finalize(status=status)
    return steps


def finalize_status_steps_for_agent(agent: "Agent", status: str = "stopped") -> list["StatusStep"]:
    """Finalize all remaining uncompleted steps owned by an agent at end of turn."""
    context = getattr(agent, "context", None)
    if not context or not getattr(context, "id", None):
        return []
    with _ACTIVE_STEPS_LOCK:
        all_steps = list(_ACTIVE_STEPS_BY_CONTEXT.get(context.id, set()))
        # Only finalize steps explicitly bound to this agent; context-level steps (agent=None)
        # belong to context lifecycle, not an individual agent monologue turn.
        agent_steps = [s for s in all_steps if s.agent is agent]
        context_steps = _ACTIVE_STEPS_BY_CONTEXT.get(context.id)
        if context_steps:
            for s in agent_steps:
                context_steps.discard(s)
            if not context_steps:
                _ACTIVE_STEPS_BY_CONTEXT.pop(context.id, None)

    for step in agent_steps:
        if not step.is_finished:
            step._force_finalize(status=status)
    return agent_steps


class StatusStep:
    """Manages the lifecycle of a single process/status step."""

    def __init__(
        self,
        agent: Optional["Agent"] = None,
        context: Optional["AgentContext"] = None,
        heading: str = "",
        content: str = "",
        type: str = "util",
        kvps: Optional[dict[str, Any]] = None,
        step_id: Optional[str] = None,
        bind_to_turn: bool = True,
    ):
        self.agent = agent
        self.context = context or (agent.context if agent else None)
        self.heading = heading
        self.content = content
        self.type = type or "util"
        self._initial_kvps = dict(kvps or {})
        self.step_id = step_id
        self.bind_to_turn = bind_to_turn

        self._item: Optional["LogItem"] = None
        self._initial_guid: str = ""
        self._initial_turn_started: Optional[float] = None
        self._initial_loop_data: Any = None
        self._finished: bool = False
        self._cancelled: bool = False

        if self.agent:
            self._initial_turn_started = getattr(self.agent, "_turn_started", None)
            self._initial_loop_data = getattr(self.agent, "loop_data", None)

        if self.context and getattr(self.context, "log", None):
            self._initial_guid = getattr(self.context.log, "guid", "")
            initial_kvps = {**self._initial_kvps}
            initial_kvps["finished"] = False
            try:
                self._item = self.context.log.log(
                    type=self.type,
                    heading=self.heading,
                    content=self.content,
                    kvps=initial_kvps,
                    id=self.step_id,
                )
            except Exception:
                self._item = None

        register_active_step(self)

    @property
    def is_finished(self) -> bool:
        return self._finished

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    @property
    def item(self) -> Optional["LogItem"]:
        return self._item

    def _is_active(self) -> bool:
        """Verify context, log GUID, and owning turn remain active."""
        if not self.context or not getattr(self.context, "log", None):
            return False

        # 1. Context removal check: verify context is still resident in AgentContext
        try:
            from agent import AgentContext

            if AgentContext.get(self.context.id) is not self.context:
                return False
        except Exception:
            pass

        # 2. Log GUID check: verify chat has not been reset or cleared
        current_guid = getattr(self.context.log, "guid", "")
        if self._initial_guid and current_guid != self._initial_guid:
            return False

        # 3. Turn binding check: verify owning turn has not terminated or transitioned
        if self.bind_to_turn and self.agent and self._initial_turn_started is not None:
            if not getattr(self.agent, "_turn_active", True):
                return False
            current_turn = getattr(self.agent, "_turn_started", None)
            if current_turn != self._initial_turn_started:
                return False
            current_loop_data = getattr(self.agent, "loop_data", None)
            if self._initial_loop_data is not None and current_loop_data is not self._initial_loop_data:
                return False

        return True

    def update(
        self,
        heading: Optional[str] = None,
        content: Optional[str] = None,
        kvps: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        """Update the active step's heading, content, or metadata."""
        if self._finished or not self._is_active() or not self._item:
            return
        if heading is not None:
            self.heading = heading
        if content is not None:
            self.content = content

        merged_kvps = dict(getattr(self._item, "kvps", None) or {})
        if kvps:
            merged_kvps.update(kvps)
        if kwargs:
            merged_kvps.update(kwargs)
        # In-flight updates must never mark finished
        merged_kvps["finished"] = False

        try:
            self._item.update(
                type=self.type,
                heading=self.heading,
                content=self.content,
                kvps=merged_kvps,
            )
        except Exception:
            pass

    def complete(
        self,
        heading: Optional[str] = None,
        content: Optional[str] = None,
        kvps: Optional[dict[str, Any]] = None,
        status: str = "completed",
        **kwargs: Any,
    ) -> None:
        """Mark the step as successfully finished."""
        if self._finished:
            return
        self._finished = True
        deregister_active_step(self)
        if not self._is_active() or not self._item:
            return

        if heading is not None:
            self.heading = heading
        if content is not None:
            self.content = content

        final_kvps = dict(getattr(self._item, "kvps", None) or {})
        if kvps:
            final_kvps.update(kvps)
        if kwargs:
            final_kvps.update(kwargs)
        # Terminal status cannot be overridden by caller kvps
        final_kvps["finished"] = True
        final_kvps["status"] = status

        try:
            self._item.update(
                type=self.type,
                heading=self.heading,
                content=self.content,
                kvps=final_kvps,
            )
        except Exception:
            pass

    def fail(
        self,
        error: Optional[str | Exception] = None,
        heading: Optional[str] = None,
        content: Optional[str] = None,
        kvps: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        """Mark the step as failed with an optional error message."""
        if self._finished:
            return
        self._finished = True
        deregister_active_step(self)
        if not self._is_active() or not self._item:
            return

        err_text = str(error) if error is not None else ""
        if heading is not None:
            self.heading = heading
        elif err_text and not self.heading.endswith("(Failed)"):
            self.heading = f"{self.heading} (Failed)" if self.heading else "Failed"

        if content is not None:
            self.content = content
        elif err_text:
            self.content = f"{self.content}\n\nError: {err_text}".strip()

        final_kvps = dict(getattr(self._item, "kvps", None) or {})
        if kvps:
            final_kvps.update(kvps)
        if kwargs:
            final_kvps.update(kwargs)
        # Terminal status cannot be overridden by caller kvps
        final_kvps["finished"] = True
        final_kvps["status"] = "failed"
        if err_text:
            final_kvps["error"] = err_text

        try:
            self._item.update(
                type=self.type,
                heading=self.heading,
                content=self.content,
                kvps=final_kvps,
            )
        except Exception:
            pass

    def cancel(self, heading: Optional[str] = None) -> None:
        """Mark the step as cancelled (e.g. on task cancellation or user stop)."""
        if self._finished:
            return
        self._finished = True
        self._cancelled = True
        deregister_active_step(self)
        if not self._is_active() or not self._item:
            return

        if heading is not None:
            self.heading = heading
        elif not self.heading.endswith("(Cancelled)"):
            self.heading = f"{self.heading} (Cancelled)" if self.heading else "Cancelled"

        final_kvps = dict(getattr(self._item, "kvps", None) or {})
        # Terminal status cannot be overridden by caller kvps
        final_kvps["finished"] = True
        final_kvps["status"] = "cancelled"

        try:
            self._item.update(
                type=self.type,
                heading=self.heading,
                content=self.content,
                kvps=final_kvps,
            )
        except Exception:
            pass

    def _force_finalize(self, status: str = "stopped") -> None:
        """Host-initiated finalization on turn end or context stop/reset."""
        if self._finished:
            return
        self._finished = True
        if status in ("stopped", "cancelled", "intervened"):
            self._cancelled = True
        deregister_active_step(self)

        # Skip caller _is_active() checks because turn is already tearing down
        if not self._item:
            return

        final_status = (
            "cancelled"
            if status in ("stopped", "cancelled", "intervened")
            else "failed"
            if status in ("error", "failed")
            else "completed"
        )
        if final_status == "cancelled" and not self.heading.endswith("(Cancelled)"):
            self.heading = f"{self.heading} (Cancelled)" if self.heading else "Cancelled"
        elif final_status == "failed" and not self.heading.endswith("(Failed)"):
            self.heading = f"{self.heading} (Failed)" if self.heading else "Failed"

        final_kvps = dict(getattr(self._item, "kvps", None) or {})
        final_kvps["finished"] = True
        final_kvps["status"] = final_status

        try:
            self._item.update(
                type=self.type,
                heading=self.heading,
                content=self.content,
                kvps=final_kvps,
            )
        except Exception:
            pass

    def __enter__(self) -> "StatusStep":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            if issubclass(exc_type, asyncio.CancelledError):
                self.cancel()
            else:
                self.fail(error=exc_val)
        else:
            self.complete()
        return False

    async def __aenter__(self) -> "StatusStep":
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            if issubclass(exc_type, asyncio.CancelledError):
                self.cancel()
            else:
                self.fail(error=exc_val)
        else:
            self.complete()
        return False

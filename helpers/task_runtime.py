"""Per-context async task runtime.

This is the single registry behind the `task` tool, `code_execution_tool(wait:false)`
and `call_subordinate(wait:false)`. It deliberately reuses the parallel job
registry in :mod:`helpers.parallel_tools` (same per-`AgentContext` store, same
`ParallelJob` records, same deferred-task plumbing) instead of adding a second
scheduler, so `parallel` and `task` always see one consistent set of jobs.

Two kinds of running work are supported:

* **deferred** jobs (subordinates, generic tools) poll a `DeferredTask` that
  runs on the shared background event loop.
* **cooperative** jobs (terminal sessions) expose a `poller` coroutine that is
  driven from the agent loop, because the PTY reader is bound to the loop that
  created the shell and cannot be awaited from the shared background loop.

Contract highlights:

* ids are ``task-<8 hex>``, stable, never reused.
* ``await`` never kills anything; a timeout returns a live snapshot.
* ``await``/``collect`` deliver each finished task exactly once and then drop it.
* results larger than :data:`OFFLOAD_THRESHOLD` are written to
  ``usr/tool-results/<task_id>.txt`` and only a preview goes to the model.
"""

from __future__ import annotations

import asyncio
import json
import threading
import os
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from helpers import files
from helpers.parallel_tools import (
    DEFAULT_TIMEOUT_SECONDS,
    POLL_INTERVAL_SECONDS,
    TERMINAL_STATES,
    ParallelJob,
    _finish_job,
    _jobs_for_context,
    cleanup_parallel_job,
    coerce_bool,
    new_job_id,
    refresh_parallel_jobs,
)

if TYPE_CHECKING:
    from agent import Agent, AgentContext


TASK_ID_PREFIX = "task"
TASK_AWAIT_TIMEOUT = DEFAULT_TIMEOUT_SECONDS
OFFLOAD_THRESHOLD = 16_000
PREVIEW_CHARS = 4_000
LOGS_TAIL_LINES = 200
RESULT_DIR_PARTS = ("usr", "tool-results")

# Tools that implement `wait: false` themselves. Starting them through the
# generic background worker would give them a throwaway context, which breaks
# persistent terminal sessions and subordinate continuation.
WAIT_AWARE_TOOLS = frozenset(
    {"code_execution_tool", "code_execution_remote", "call_subordinate", "subagent"}
)


# ---------------------------------------------------------------------------
# ids and records
# ---------------------------------------------------------------------------


def new_task_id() -> str:
    return new_job_id(prefix=TASK_ID_PREFIX)


def normalize_task_ids(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [item for item in (part.strip() for part in raw.split(",")) if item]
    if isinstance(raw, (list, tuple, set)):
        return [str(item).strip() for item in raw if str(item).strip()]
    raise ValueError("`task_id`/`task_ids` must be a string or an array of strings.")


def normalize_timeout(value: Any, default: float = TASK_AWAIT_TIMEOUT) -> float:
    if value in (None, ""):
        return float(default)
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"`timeout` must be a number of seconds, got {value!r}."
        ) from exc
    if timeout < 0:
        raise ValueError("`timeout` must be zero or greater.")
    return timeout


def register_task(
    context: "AgentContext",
    *,
    tool_name: str,
    args: dict[str, Any] | None = None,
    kind: str = "tool",
    task_id: str | None = None,
    poller: Callable[[ParallelJob], Awaitable[None]] | None = None,
    canceller: Callable[[ParallelJob], Awaitable[None]] | None = None,
    sync_canceller: Callable[[ParallelJob], None] | None = None,
    child_context_id: str | None = None,
    deferred_task: Any = None,
    log_item: Any = None,
    parent_agent: "Agent | None" = None,
) -> ParallelJob:
    """Create and register a running task record in the context store."""

    job = ParallelJob(
        id=task_id or new_task_id(),
        parent_context_id=context.id,
        index=0,
        tool_name=tool_name,
        tool_args=dict(args or {}),
        kind=kind,  # type: ignore[arg-type]
        parent_agent=parent_agent,
    )
    job.state = "running"
    job.started_at = time.time()
    job.poller = poller
    job.canceller = canceller
    job.sync_canceller = sync_canceller
    job.deferred_task = deferred_task
    job.worker_context_id = child_context_id
    job.log_item = log_item
    _jobs_for_context(context)[job.id] = job
    return job


def finish_task(
    job: ParallelJob,
    state: str,
    *,
    result: str | None = None,
    error: str | None = None,
) -> ParallelJob:
    """Finish a task, offloading oversized results before anyone reads them."""

    was_terminal = job.state in TERMINAL_STATES
    _finish_job(job, state, result=result, error=error)  # type: ignore[arg-type]
    ensure_offload(job)
    if not was_terminal:
        notify_job_completion(job)
    return job


def notify_job_completion(job: ParallelJob) -> None:
    with job.wake_lock:
        if job.wake_notified or job.delivered or job.state not in TERMINAL_STATES:
            return
        job.wake_notified = True
        job.announced = True
        parent = getattr(job, "parent_agent", None)
        ctx = getattr(parent, "context", None) if parent else None
        if job.state != "cancelled" and ctx is not None and not _tracked_subagent(job):
            with _wake_lock(ctx):
                if not _context_idle(ctx) or not _wake_for_tasks(ctx, [job.id]):
                    _queue_pending_wake(ctx, job.id)
                    if _context_idle(ctx):
                        _schedule_wake_retry(ctx)


def mark_job_delivered(context: Any, job: ParallelJob) -> None:
    with job.wake_lock:
        job.delivered = True
        drop_pending_wake(context, job.id)


PENDING_WAKES_KEY = "_pending_task_wakes"
ACTIVE_WAKES_KEY = "_active_completion_wakes"
_WAKE_LOCK_INIT = threading.Lock()


def _wake_lock(context: Any) -> Any:
    with _WAKE_LOCK_INIT:
        lock = getattr(context, "_completion_wake_lock", None)
        if lock is None:
            lock = threading.RLock()
            setattr(context, "_completion_wake_lock", lock)
        return lock


def parallel_work_counts(context: Any) -> dict[str, int]:
    """Best-effort snapshot; does not initialize or mutate context state."""
    jobs = context.get_data("_parallel_jobs")
    pending = context.get_data(PENDING_WAKES_KEY)
    active = context.get_data(ACTIVE_WAKES_KEY)
    return {
        "active_background_jobs": sum(
            job.state not in TERMINAL_STATES for job in jobs.copy().values()
        ) if isinstance(jobs, dict) else 0,
        "pending_completion_wakes": len(pending) if isinstance(pending, list) else 0,
        "active_completion_wakes": len(active) if isinstance(active, set) else 0,
    }


def _tracked_subagent(job: ParallelJob) -> bool:
    child_id = str(getattr(job, "worker_context_id", "") or "")
    if not child_id:
        return False
    try:
        from usr.plugins.a0_subagents.helpers import store

        return child_id in store.load()
    except Exception:
        return False


def _context_idle(context: Any) -> bool:
    is_running = getattr(context, "is_running", None)
    return not (callable(is_running) and is_running())


def _queue_pending_wake(context: Any, task_id: str) -> None:
    with _wake_lock(context):
        if wakes_suppressed(context):
            return
        try:
            getter = getattr(context, "get_data", None)
            setter = getattr(context, "set_data", None)
            if not callable(getter) or not callable(setter):
                return
            pending = list(getter(PENDING_WAKES_KEY) or [])
            if task_id not in pending:
                pending.append(task_id)
            setter(PENDING_WAKES_KEY, pending)
        except Exception:
            pass


SUPPRESS_WAKES_KEY = "_task_wakes_suppressed"


def suppress_wakes(context: Any) -> None:
    """User hit Stop: background completions must not start an unprompted turn."""
    with _wake_lock(context):
        try:
            setter = getattr(context, "set_data", None)
            if callable(setter):
                setter(SUPPRESS_WAKES_KEY, True)
        except Exception:
            pass


def resume_wakes(context: Any) -> None:
    with _wake_lock(context):
        try:
            setter = getattr(context, "set_data", None)
            if callable(setter):
                setter(SUPPRESS_WAKES_KEY, False)
        except Exception:
            pass


def wakes_suppressed(context: Any) -> bool:
    try:
        getter = getattr(context, "get_data", None)
        return bool(getter(SUPPRESS_WAKES_KEY)) if callable(getter) else False
    except Exception:
        return False


def drop_pending_wake(context: Any, task_id: str) -> None:
    """A task delivered in-turn must not wake the agent again when it finishes."""
    with _wake_lock(context):
        try:
            getter = getattr(context, "get_data", None)
            setter = getattr(context, "set_data", None)
            if not callable(getter) or not callable(setter):
                return
            pending = list(getter(PENDING_WAKES_KEY) or [])
            if task_id in pending:
                pending = [item for item in pending if item != task_id]
                setter(PENDING_WAKES_KEY, pending)
        except Exception:
            pass


def clear_pending_wakes(context: Any) -> None:
    with _wake_lock(context):
        try:
            setter = getattr(context, "set_data", None)
            if callable(setter):
                setter(PENDING_WAKES_KEY, [])
        except Exception:
            pass


def pop_pending_wakes(context: Any) -> list[str]:
    with _wake_lock(context):
        try:
            getter = getattr(context, "get_data", None)
            setter = getattr(context, "set_data", None)
            if not callable(getter) or not callable(setter):
                return []
            pending = list(getter(PENDING_WAKES_KEY) or [])
            if pending:
                setter(PENDING_WAKES_KEY, [])
            return pending
        except Exception:
            return []


WAKE_CHAIN_KEY = "_task_wake_chain"
WAKE_CHAIN_WINDOW = 30.0
WAKE_RETRY_KEY = "_task_wake_retry_scheduled"
MAX_WAKE_CHAIN = 8


def _wake_chain_allows(context: Any) -> bool:
    """Bound autonomous wake chains: each wake can start more background work."""
    import time as _time

    getter = getattr(context, "get_data", None)
    setter = getattr(context, "set_data", None)
    if not callable(getter) or not callable(setter):
        return True
    state = getter(WAKE_CHAIN_KEY) or {}
    count = int(state.get("count") or 0) if isinstance(state, dict) else 0
    last = float(state.get("at") or 0) if isinstance(state, dict) else 0
    if _time.time() - last > WAKE_CHAIN_WINDOW:
        count = 0
    if count >= MAX_WAKE_CHAIN:
        return False
    setter(WAKE_CHAIN_KEY, {"count": count + 1, "at": _time.time()})
    return True


def _schedule_wake_retry(context: Any) -> None:
    """Retry a capped flush after the chain window, so a completion is not stranded."""
    try:
        getter = getattr(context, "get_data", None)
        setter = getattr(context, "set_data", None)
        if not callable(getter) or not callable(setter) or getter(WAKE_RETRY_KEY):
            return
        loop = asyncio.get_running_loop()
        setter(WAKE_RETRY_KEY, True)
    except Exception:
        return

    async def retry() -> None:
        try:
            await asyncio.sleep(WAKE_CHAIN_WINDOW + 1)
            setter(WAKE_RETRY_KEY, False)
            await flush_pending_wakes(context)
        except Exception:
            pass

    try:
        loop.create_task(retry())
    except Exception:
        try:
            setter(WAKE_RETRY_KEY, False)
        except Exception:
            pass


def _wake_for_tasks(context: Any, task_ids: list[str]) -> bool:
    ids = [task_id for task_id in dict.fromkeys(task_ids) if task_id]
    if not ids or wakes_suppressed(context):
        return False
    getter = getattr(context, "get_data", None)
    setter = getattr(context, "set_data", None)
    previous_chain = getter(WAKE_CHAIN_KEY) if callable(getter) else None
    if not _wake_chain_allows(context):
        return False
    try:
        from agent import UserMessage

        listed = ", ".join(ids)
        wake_text = (
            f"Background task(s) {listed} finished. Collect or inspect the results "
            "with the `task` tool and continue the user's request."
        )
        getter = getattr(context, "get_data", None)
        setter = getattr(context, "set_data", None)
        active = getter(ACTIVE_WAKES_KEY) if callable(getter) else None
        if not isinstance(active, set):
            active = set()
            if callable(setter):
                setter(ACTIVE_WAKES_KEY, active)
        token = object()
        active.add(token)
        try:
            task = context.communicate(
                UserMessage("", system_message=[wake_text]), only_if_idle=True
            )
            if task is None:
                active.discard(token)
                if callable(setter):
                    setter(WAKE_CHAIN_KEY, previous_chain)
                return False
            callback = getattr(task, "add_done_callback", None)
            if callable(callback):
                callback(lambda _future: active.discard(token))
            else:
                active.discard(token)
        except BaseException:
            active.discard(token)
            raise
        return True
    except Exception:
        if callable(setter):
            setter(WAKE_CHAIN_KEY, previous_chain)
        return False


async def flush_pending_wakes(context: Any) -> bool:
    """Wake an idle context for tasks that finished during a running turn."""
    with _wake_lock(context):
        if not _context_idle(context):
            return False
        if wakes_suppressed(context):
            clear_pending_wakes(context)
            return False
        pending = pop_pending_wakes(context)
        if not pending:
            return False
        if _wake_for_tasks(context, pending):
            return True
        for task_id in pending:
            _queue_pending_wake(context, task_id)
        if _context_idle(context):
            _schedule_wake_retry(context)
        return False


def result_file_path(task_id: str) -> str:
    return files.get_abs_path(*RESULT_DIR_PARTS, f"{task_id}.txt")


def ensure_offload(job: ParallelJob) -> ParallelJob:
    """Move a long result out of the model context into a result file."""

    text = job.result
    if text is None:
        if job.preview is None and job.output:
            job.preview = tail_text(job.output, PREVIEW_CHARS)
        return job
    if job.result_path:
        return job
    if len(text) <= OFFLOAD_THRESHOLD:
        if job.preview is None:
            job.preview = text
        return job

    path = result_file_path(job.id)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        job.result_path = path
        job.preview = (
            text[:PREVIEW_CHARS]
            + f"\n...(output truncated, {len(text)} chars total; full result: {path})"
        )
    except OSError as exc:  # pragma: no cover - defensive, disk problems
        # Offload failed, so the full text cannot be referenced from disk. Returning
        # only a bare 4,000-char head silently discarded the rest of the output with
        # nothing telling the model that it had been cut. Say so, and keep the tail
        # too, so an error at the END of a long log stays visible.
        job.preview = (
            f"{text[:PREVIEW_CHARS]}\n"
            f"...(offload failed: {exc}; output truncated to "
            f"{PREVIEW_CHARS} of {len(text)} chars, no file written)\n"
            f"{tail_text(text, PREVIEW_CHARS)}"
        )
        job.error = job.error or f"Failed to offload task result: {exc}"
    return job


def tail_text(text: str, limit: int) -> str:
    if limit <= 0:
        # `text[-0:]` is the WHOLE string: a zero/negative limit must not expand.
        return ""
    if len(text) <= limit:
        return text
    return text[-limit:]


# ---------------------------------------------------------------------------
# store access
# ---------------------------------------------------------------------------


def _store(agent: "Agent") -> dict[str, ParallelJob]:
    return _jobs_for_context(agent.context)


def _require(store: dict[str, ParallelJob], ids: list[str]) -> None:
    missing = [task_id for task_id in ids if task_id not in store]
    if missing:
        raise ValueError(f"Unknown task id(s): {', '.join(missing)}")


async def refresh_tasks(agent: "Agent", *, announce: bool = True) -> list[ParallelJob]:
    """Refresh every job in this context (deferred and cooperative)."""

    return await refresh_parallel_jobs(agent, announce=announce)


def task_snapshot(job: ParallelJob, *, include_result: bool = True) -> dict[str, Any]:
    ensure_offload(job)
    data: dict[str, Any] = {
        "task_id": job.id,
        "tool_name": job.tool_name,
        "kind": job.kind,
        "state": job.state,
        "duration_seconds": round(job.elapsed(), 3),
    }
    if job.kind == "terminal":
        data["session"] = job.tool_args.get("session", 0)
    if job.worker_context_id:
        data["context_id"] = job.worker_context_id
    if job.error:
        data["error"] = job.error
    if include_result:
        if job.result_path:
            data["result_path"] = job.result_path
        elif job.result is not None:
            data["result"] = job.result
    if job.preview and "result" not in data:
        data["preview"] = job.preview
    return data


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------


async def status_tasks(agent: "Agent", ids: list[str]) -> list[dict[str, Any]]:
    ids = normalize_task_ids(ids)
    if not ids:
        raise ValueError("No task ids were provided to status.")
    await refresh_tasks(agent)
    store = _store(agent)
    _require(store, ids)
    return [task_snapshot(store[task_id], include_result=False) for task_id in ids]


async def await_tasks(
    agent: "Agent",
    ids: Any,
    timeout: Any = None,
    *,
    collect: bool = True,
) -> list[dict[str, Any]]:
    """Wait for tasks. A timeout returns a live snapshot and never kills."""

    task_ids = normalize_task_ids(ids)
    if not task_ids:
        raise ValueError("No task ids were provided to await.")

    deadline = time.time() + normalize_timeout(timeout)
    timed_out: set[str] = set()

    while True:
        # Results are returned by this call, so suppress "collect it" notices.
        await refresh_tasks(agent, announce=False)
        store = _store(agent)
        _require(store, task_ids)
        active = [
            store[task_id]
            for task_id in task_ids
            if store[task_id].state not in TERMINAL_STATES
        ]
        if not active:
            break
        if time.time() >= deadline:
            timed_out = {job.id for job in active}
            break
        await asyncio.sleep(
            max(0.01, min(POLL_INTERVAL_SECONDS, deadline - time.time()))
        )

    snapshots: list[dict[str, Any]] = []
    for task_id in task_ids:
        job = store[task_id]
        snapshot = task_snapshot(job, include_result=True)
        if job.id in timed_out:
            snapshot["wait_timed_out"] = True
        elif job.state in TERMINAL_STATES:
            # Its result is in this response; a later detached refresh must not
            # tell the model to collect work it already has.
            mark_job_delivered(agent.context, job)
        snapshots.append(snapshot)

    if collect:
        await _drop_finished(agent, task_ids, store)
    return snapshots


async def collect_tasks(agent: "Agent", ids: Any) -> list[dict[str, Any]]:
    """Return and remove finished tasks; running tasks are left untouched."""

    task_ids = normalize_task_ids(ids)
    if not task_ids:
        raise ValueError("No task ids were provided to collect.")
    await refresh_tasks(agent)
    store = _store(agent)
    _require(store, task_ids)

    snapshots: list[dict[str, Any]] = []
    for task_id in task_ids:
        job = store[task_id]
        snapshot = task_snapshot(job, include_result=True)
        if job.state not in TERMINAL_STATES:
            snapshot["still_running"] = True
        snapshots.append(snapshot)

    await _drop_finished(agent, task_ids, store)
    return snapshots


async def cancel_tasks(agent: "Agent", ids: Any) -> list[dict[str, Any]]:
    task_ids = normalize_task_ids(ids)
    if not task_ids:
        raise ValueError("No task ids were provided to cancel.")
    await refresh_tasks(agent)
    store = _store(agent)
    _require(store, task_ids)

    snapshots: list[dict[str, Any]] = []
    for task_id in task_ids:
        job = store[task_id]
        if job.state not in TERMINAL_STATES:
            await _cancel(job)
        snapshot = task_snapshot(job, include_result=True)
        snapshots.append(snapshot)
        mark_job_delivered(agent.context, job)
        await cleanup_parallel_job(agent, job)
        store.pop(task_id, None)
    return snapshots


async def logs_task(
    agent: "Agent",
    task_id: str,
    tail: Any = LOGS_TAIL_LINES,
) -> dict[str, Any]:
    ids = normalize_task_ids(task_id)
    if len(ids) != 1:
        raise ValueError("`logs` requires exactly one `task_id`.")
    try:
        limit = int(tail) if tail not in (None, "") else LOGS_TAIL_LINES
    except (TypeError, ValueError) as exc:
        raise ValueError(f"`tail` must be an integer, got {tail!r}.") from exc
    limit = max(1, limit)

    await refresh_tasks(agent)
    store = _store(agent)
    _require(store, ids)
    job = store[ids[0]]
    ensure_offload(job)

    text = job.result if job.result is not None else (job.output or "")
    data: dict[str, Any] = {
        "task_id": job.id,
        "tool_name": job.tool_name,
        "state": job.state,
        "duration_seconds": round(job.elapsed(), 3),
    }
    if job.error:
        data["error"] = job.error
    if job.result_path:
        data["result_path"] = job.result_path
    lines = text.splitlines()
    if len(lines) > limit:
        data["truncated"] = True
        data["tail"] = "\n".join(lines[-limit:])
    else:
        data["tail"] = text
    return data


async def list_tasks(agent: "Agent") -> list[dict[str, Any]]:
    await refresh_tasks(agent)
    return [
        task_snapshot(job, include_result=False) for job in _store(agent).values()
    ]


# ---------------------------------------------------------------------------
# internals
# ---------------------------------------------------------------------------


async def _drop_finished(
    agent: "Agent",
    task_ids: list[str],
    store: dict[str, ParallelJob],
) -> None:
    for task_id in task_ids:
        job = store.get(task_id)
        if not job or job.state not in TERMINAL_STATES:
            continue
        mark_job_delivered(agent.context, job)
        await cleanup_parallel_job(agent, job)
        store.pop(task_id, None)


async def _cancel(job: ParallelJob) -> None:
    canceller = job.canceller
    if callable(canceller):
        try:
            await canceller(job)
        except Exception as exc:  # noqa: BLE001 - cancel must not mask state
            job.error = job.error or f"Cancel failed: {exc}"
    task = job.deferred_task
    if task is not None and task.is_alive():
        task.kill()
    finish_task(job, "cancelled", error=job.error or "Task was cancelled.")


def cancel_context_tasks_sync(
    context: "AgentContext", *, clear: bool = True, reason: str = "Context was removed."
) -> None:
    """Cancel a context's non-terminal parallel jobs (sync, best effort).

    `clear=True` also drops every record, which is right when the context itself
    is going away (`AgentContext.remove`) or being reset. A user **Stop** passes
    `clear=False`: the chat survives, so any job that already finished carries a
    result the model was told to collect with `task action:"await"`, and wiping
    the store made that await fail with "not found".
    """

    from helpers.parallel_tools import PARALLEL_JOBS_KEY

    store = context.get_data(PARALLEL_JOBS_KEY)
    if not isinstance(store, dict):
        return
    for job in list(store.values()):
        if not isinstance(job, ParallelJob) or job.state in TERMINAL_STATES:
            continue
        canceller = job.sync_canceller
        if callable(canceller):
            try:
                canceller(job)
            except Exception:  # noqa: BLE001 - removal must not raise
                pass
        task = job.deferred_task
        try:
            if task is not None and task.is_alive():
                task.kill()
        except Exception:  # noqa: BLE001 - removal must not raise
            pass
        finish_task(job, "cancelled", error=reason)
    if clear:
        store.clear()


# ---------------------------------------------------------------------------
# formatting
# ---------------------------------------------------------------------------


def format_started(job: ParallelJob) -> str:
    payload = {
        "status": "started",
        **task_snapshot(job, include_result=False),
        "instruction": (
            "Task is running in the background. Use the `task` tool with "
            f'`action: "await"` and `task_id: "{job.id}"` to collect the result, '
            "or `action: \"cancel\"` to stop it."
        ),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def format_tasks(snapshots: list[dict[str, Any]]) -> str:
    if not snapshots:
        return json.dumps(
            {"status": "empty", "tasks": []}, ensure_ascii=False, separators=(",", ":")
        )
    states = [snapshot.get("state") for snapshot in snapshots]
    active = any(state not in TERMINAL_STATES for state in states)
    timed_out = any(snapshot.get("wait_timed_out") for snapshot in snapshots)
    if active:
        status = "running"
    elif states and all(state == "success" for state in states):
        status = "success"
    elif states and all(state == "cancelled" for state in states):
        status = "cancelled"
    elif any(state == "success" for state in states):
        status = "partial"
    else:
        status = "error"

    payload: dict[str, Any] = {"status": status, "tasks": snapshots}
    if timed_out:
        payload["wait_timeout"] = True
        payload["instruction"] = (
            "Some tasks are still running. Await them again later or cancel them; "
            "the wait timeout did not stop them."
        )
    elif active:
        payload["instruction"] = (
            "Some tasks are still running. Use `task` `action: \"await\"` with their "
            "`task_id`s to collect them later."
        )
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


__all__ = [
    "LOGS_TAIL_LINES",
    "OFFLOAD_THRESHOLD",
    "PREVIEW_CHARS",
    "TASK_ID_PREFIX",
    "WAIT_AWARE_TOOLS",
    "await_tasks",
    "cancel_context_tasks_sync",
    "cancel_tasks",
    "coerce_bool",
    "collect_tasks",
    "ensure_offload",
    "finish_task",
    "format_started",
    "format_tasks",
    "list_tasks",
    "logs_task",
    "new_task_id",
    "normalize_task_ids",
    "normalize_timeout",
    "refresh_tasks",
    "register_task",
    "result_file_path",
    "status_tasks",
    "tail_text",
    "task_snapshot",
]

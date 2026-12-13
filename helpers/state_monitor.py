from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, TYPE_CHECKING

from helpers import runtime
from helpers.print_style import PrintStyle
from helpers.state_snapshot import (
    StateRequestV1,
    advance_state_request_after_snapshot,
    build_snapshot_from_request,
)
from helpers.ws import ConnectionIdentity, ConnectionNotFoundError, _ws_debug_enabled, ws_debug
from helpers.ws_manager import STATE_PUSH_EVENT

if TYPE_CHECKING:  # pragma: no cover - hints only
    from helpers.ws_manager import WsManager


@dataclass
class ConnectionProjection:
    namespace: str
    sid: str
    request: StateRequestV1 | None = None
    seq: int = 0
    seq_base: int = 0
    request_generation: int = 0
    # Incremented on every dirty signal. Used to coalesce bursts without delaying
    # pushes indefinitely during continuous activity (throttled coalescing).
    dirty_version: int = 0
    pushed_version: int = 0
    collections_dirty_version: int = 0
    # Collections have their own cursor. `pushed_version` is the LOG cursor and is
    # advanced by every push, so comparing collections against it made the deferred
    # retry unreachable: the dirty collection mark was always <= pushed_version.
    collections_pushed_version: int = 0
    # When collections were last shipped. Collections are the chat/task/notification
    # lists (~141 KB here with 277 chats); rebuilding them for every streamed log
    # item made a turn feel like a slideshow over the tunnel.
    collections_pushed_at: float = 0.0
    # Log guid observed in the last emitted snapshot. A reset (chat compaction,
    # context reset) starts a new guid and restarts item numbering at 0; the
    # client's cursor belongs to the OLD log, so the next push must be a full
    # window instead of an incremental delta it can never page from.
    log_guid: str = ""
    # Development-only diagnostics - last known cause of the most recent dirty wave.
    dirty_reason: str | None = None
    dirty_wave_id: str | None = None
    created_at: float = field(default_factory=time.time)


class StateMonitor:
    """Per-sid dirty tracking with debounced snapshot push scheduling."""

    # Minimum seconds between two pushes that carry collections, even if a log item
    # marked them dirty. A turn creates and updates many log items; only the first
    # push needs the list, and the last one refreshes it after the turn settles.
    # (fork) collections throttling; upstream's faster 0.025 s stream debounce wins.
    COLLECTIONS_MIN_INTERVAL_S = 1.0

    def __init__(self, debounce_seconds: float = 0.025) -> None:
        self.debounce_seconds = float(debounce_seconds)
        self._lock = threading.RLock()
        self._projections: dict[ConnectionIdentity, ConnectionProjection] = {}
        self._debounce_handles: dict[ConnectionIdentity, asyncio.TimerHandle] = {}
        self._push_tasks: dict[ConnectionIdentity, asyncio.Task[None]] = {}
        self._manager: WsManager | None = None
        self._emit_handler_id: str | None = None
        self._dispatcher_loop: asyncio.AbstractEventLoop | None = None
        self._dirty_wave_seq: int = 0

    def bind_manager(self, manager: "WsManager", *, handler_id: str | None = None) -> None:
        with self._lock:
            self._manager = manager
            if handler_id:
                self._emit_handler_id = handler_id
            # Use the manager's dispatcher loop for all scheduling so mark_dirty can be
            # invoked safely from non-async contexts and other threads.
            self._dispatcher_loop = getattr(manager, "_dispatcher_loop", None)
        ws_debug(
            f"[StateMonitor] bind_manager handler_id={handler_id or self._emit_handler_id}"
        )

    def register_sid(self, namespace: str, sid: str) -> None:
        identity: ConnectionIdentity = (namespace, sid)
        with self._lock:
            self._projections.setdefault(
                identity, ConnectionProjection(namespace=namespace, sid=sid)
            )
        ws_debug(f"[StateMonitor] register_sid namespace={namespace} sid={sid}")

    def unregister_sid(self, namespace: str, sid: str) -> None:
        identity: ConnectionIdentity = (namespace, sid)
        with self._lock:
            handle = self._debounce_handles.pop(identity, None)
            if handle is not None:
                handle.cancel()
            task = self._push_tasks.pop(identity, None)
            if task is not None:
                task.cancel()
            self._projections.pop(identity, None)
        ws_debug(f"[StateMonitor] unregister_sid namespace={namespace} sid={sid}")

    def mark_dirty_all(self, *, reason: str | None = None) -> None:
        wave_id = None
        if _ws_debug_enabled():
            with self._lock:
                self._dirty_wave_seq += 1
                wave_id = f"all_{self._dirty_wave_seq}"
        with self._lock:
            identities = list(self._projections.keys())
        for namespace, sid in identities:
            self.mark_dirty(namespace, sid, reason=reason, wave_id=wave_id)

    def mark_dirty_for_context(
        self,
        context_id: str,
        *,
        reason: str | None = None,
        include_collections: bool = True,
    ) -> None:
        if not isinstance(context_id, str) or not context_id.strip():
            return
        target = context_id.strip()
        wave_id = None
        if _ws_debug_enabled():
            with self._lock:
                self._dirty_wave_seq += 1
                wave_id = f"ctx_{self._dirty_wave_seq}"
        with self._lock:
            identities = [
                identity
                for identity, projection in self._projections.items()
                if projection.request is not None and projection.request.context == target
            ]
        for namespace, sid in identities:
            self.mark_dirty(
                namespace,
                sid,
                reason=reason,
                wave_id=wave_id,
                include_collections=include_collections,
            )

    def update_projection(
        self,
        namespace: str,
        sid: str,
        *,
        request: StateRequestV1,
        seq_base: int,
    ) -> None:
        identity: ConnectionIdentity = (namespace, sid)
        with self._lock:
            projection = self._projections.setdefault(
                identity, ConnectionProjection(namespace=namespace, sid=sid)
            )
            projection.request = request
            projection.seq_base = seq_base
            projection.seq = seq_base
            projection.request_generation += 1
        ws_debug(
            f"[StateMonitor] update_projection namespace={namespace} sid={sid} context={request.context!r} "
            f"log_from={request.log_from} notifications_from={request.notifications_from} "
            f"timezone={request.timezone!r} seq_base={seq_base}"
        )

    def mark_dirty(
        self,
        namespace: str,
        sid: str,
        *,
        reason: str | None = None,
        wave_id: str | None = None,
        include_collections: bool = True,
    ) -> None:
        identity: ConnectionIdentity = (namespace, sid)
        loop = self._dispatcher_loop
        if loop is None or loop.is_closed():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is loop:
            self._mark_dirty_on_loop(
                identity,
                reason=reason,
                wave_id=wave_id,
                include_collections=include_collections,
            )
            return

        loop.call_soon_threadsafe(
            self._mark_dirty_on_loop,
            identity,
            reason,
            wave_id,
            include_collections,
        )

    def _mark_dirty_on_loop(
        self,
        identity: ConnectionIdentity,
        reason: str | None = None,
        wave_id: str | None = None,
        include_collections: bool = True,
    ) -> None:
        with self._lock:
            projection = self._projections.get(identity)
            if projection is None:
                return
            projection.dirty_version += 1
            if include_collections:
                projection.collections_dirty_version = projection.dirty_version
            if runtime.is_development():
                projection.dirty_reason = (
                    reason.strip()
                    if isinstance(reason, str) and reason.strip()
                    else "unknown"
                )
                projection.dirty_wave_id = wave_id
        self._schedule_debounce_on_loop(identity)

    def _schedule_debounce_on_loop(self, identity: ConnectionIdentity) -> None:
        loop = asyncio.get_running_loop()
        with self._lock:
            projection = self._projections.get(identity)
            if projection is None:
                return
            # INVARIANT.STATE.GATING: do not schedule pushes until a successful state_request
            # established seq_base for this sid.
            if projection.seq_base <= 0:
                return

            # Throttled coalescing: schedule at most one push per debounce window.
            # Do not postpone the scheduled push on subsequent dirties; this keeps
            # streaming updates live while bounding each connection's push rate.
            existing = self._debounce_handles.get(identity)
            if existing is not None and not existing.cancelled():
                return

            running = self._push_tasks.get(identity)
            if running is not None and not running.done():
                return

            handle = loop.call_later(
                self.debounce_seconds, self._on_debounce_fire, identity
            )
            self._debounce_handles[identity] = handle
            ws_debug(
                f"[StateMonitor] schedule_push namespace={projection.namespace} sid={projection.sid} "
                f"delay_s={self.debounce_seconds} "
                f"dirty={projection.dirty_version} pushed={projection.pushed_version} "
                f"reason={projection.dirty_reason!r} wave={projection.dirty_wave_id!r}"
            )

    def _on_debounce_fire(self, identity: ConnectionIdentity) -> None:
        with self._lock:
            self._debounce_handles.pop(identity, None)
            existing = self._push_tasks.get(identity)
            if existing is not None and not existing.done():
                return
            task = asyncio.create_task(self._flush_push(identity))
            self._push_tasks[identity] = task

    @staticmethod
    def _log_guid_for_context_id(context_id: str) -> str:
        """Read a context's current log guid without holding the monitor lock.

        The registry lookup takes AgentContext._contexts_lock; doing it under
        self._lock is a lock inversion with kill_process's completion callback,
        which takes the registry lock before marking state dirty.
        """
        try:
            from agent import AgentContext

            ctx = AgentContext.get(context_id)
        except Exception:
            return ""
        return getattr(getattr(ctx, "log", None), "guid", "") or ""

    async def _flush_push(self, identity: ConnectionIdentity) -> None:
        namespace, sid = identity
        task = asyncio.current_task()
        base_version = 0
        include_collections = True
        dirty_reason: str | None = None
        dirty_wave_id: str | None = None
        projection: ConnectionProjection | None = None
        request_generation = -1
        try:
            with self._lock:
                projection = self._projections.get(identity)
                manager = self._manager
                handler_id = self._emit_handler_id

                if projection is None:
                    return
                if manager is None:
                    # The handler binds the manager on connect; if not bound yet,
                    # we cannot emit. Keep dirty cleared to avoid infinite retry loops.
                    return
                if projection.seq_base <= 0:
                    # INVARIANT.STATE.GATING: no push before a successful state_request.
                    return

                request = projection.request
                if request is None:
                    return
                previous_guid = projection.log_guid
                request_generation = projection.request_generation
                base_version = projection.dirty_version
                collections_version = projection.collections_dirty_version
                collections_due = (
                    projection.collections_dirty_version
                    > projection.collections_pushed_version
                )
                if not request.collections_delta:
                    # Client cannot patch collections incrementally: it needs them.
                    include_collections = True
                else:
                    include_collections = collections_due and (
                        time.time() - projection.collections_pushed_at
                        >= self.COLLECTIONS_MIN_INTERVAL_S
                    )
                dirty_reason = projection.dirty_reason
                dirty_wave_id = projection.dirty_wave_id

            # The registry lookup acquires AgentContext._contexts_lock. Do it
            # outside the monitor lock: the cancellation callback installed by
            # communicate() takes the registry lock, then calls mark_dirty on
            # this monitor, so holding _lock across the lookup can deadlock a
            # synchronous stop.
            context_id = request.context if isinstance(request.context, str) else ""
            current_guid = (
                self._log_guid_for_context_id(context_id)
                if context_id and previous_guid
                else ""
            )

            with self._lock:
                current = self._projections.get(identity)
                if (
                    current is not projection
                    or current.request_generation != request_generation
                    or current.request != request
                    or current.log_guid != previous_guid
                ):
                    # The projection changed while the lock was released; retry
                    # from a fresh capture instead of emitting a stale snapshot.
                    loop = self._dispatcher_loop or asyncio.get_running_loop()
                    if not loop.is_closed():
                        loop.call_soon_threadsafe(
                            self._schedule_debounce_on_loop, identity
                        )
                    return
                reset_cursor = bool(current_guid) and current_guid != current.log_guid

            # Keep the original cursor around for the pre-emit request check.
            expected_request = request
            if reset_cursor:
                request = replace(request, log_from=0)

            snapshot = await build_snapshot_from_request(
                request=request,
                include_collections=include_collections,
            )

            with self._lock:
                current = self._projections.get(identity)
                if (current is not projection
                        or current.request_generation != request_generation
                        or current.request != expected_request
                        or current.log_guid != previous_guid):
                    return
                if reset_cursor:
                    # The client has not seen this guid yet: hand it the fresh
                    # cursor instead of the one that belonged to the old log.
                    projection.request = replace(
                        projection.request or request,
                        log_from=0,
                    )
                guid = snapshot.get("log_guid")
                if isinstance(guid, str) and guid:
                    projection.log_guid = guid

                # INVARIANT.STATE.SEQ_MONOTONIC + SEQ_RESET_ON_REQUEST
                projection.seq += 1
                seq = projection.seq

                # Advance cursors after successful snapshot emission (incremental mode).
                projection.request = advance_state_request_after_snapshot(request, snapshot)

                # Mark all dirties up to `base_version` as pushed. If new dirties
                # arrived while building/emitting, a follow-up push will be scheduled.
                projection.pushed_version = max(projection.pushed_version, base_version)
                if include_collections:
                    projection.collections_pushed_at = time.time()
                    projection.collections_pushed_version = max(
                        projection.collections_pushed_version,
                        collections_version,
                    )

            payload = {
                "runtime_epoch": runtime.get_runtime_id(),
                "seq": seq,
                "snapshot": snapshot,
            }

            try:
                # Diagnostics only: a full serialize on every push would re-add the
                # cost this path exists to avoid.
                logs_len = (
                    len(snapshot.get("logs", []))
                    if isinstance(snapshot.get("logs"), list)
                    else None
                )
                if _ws_debug_enabled():
                    try:
                        import json as _json

                        payload_bytes = len(_json.dumps(payload, default=str))
                    except Exception:
                        payload_bytes = -1
                else:
                    payload_bytes = -1
                ws_debug(
                    f"[StateMonitor] emit state_push namespace={namespace} sid={sid} seq={seq} "
                    f"context={request.context!r} logs_len={logs_len} bytes={payload_bytes} "
                    f"include_collections={include_collections} "
                    f"reason={dirty_reason!r} wave={dirty_wave_id!r}"
                )
                await manager.emit_to(
                    namespace,
                    sid,
                    STATE_PUSH_EVENT,
                    payload,
                    handler_id=handler_id,
                )
            except ConnectionNotFoundError:
                # Sid was removed before the emit; treat as benign.
                ws_debug(
                    f"[StateMonitor] emit skipped: sid not found namespace={namespace} sid={sid}"
                )
                return
            except RuntimeError:
                # Dispatcher loop may be closing (e.g., during shutdown or test teardown).
                ws_debug(
                    f"[StateMonitor] emit skipped: dispatcher closing namespace={namespace} sid={sid}"
                )
                return
        finally:
            follow_up = False
            collections_wait = 0.0
            dirty_version = 0
            pushed_version = 0
            retry_new_request = False
            with self._lock:
                if task is not None and self._push_tasks.get(identity) is task:
                    self._push_tasks.pop(identity, None)
                current = self._projections.get(identity)
                running = self._push_tasks.get(identity)
                retry_new_request = (
                    current is not None
                    and (current is not projection or current.request_generation != request_generation)
                    and current.dirty_version > current.pushed_version
                    and (running is None or running.done())
                )
                projection = current
                if projection is not None:
                    dirty_version = projection.dirty_version
                    pushed_version = projection.pushed_version
                    follow_up = dirty_version > pushed_version
                    # Collections were skipped by the rate cap: make sure a later
                    # push delivers them instead of waiting for the next log item.
                    if (
                        not follow_up
                        and projection.request is not None
                        and projection.request.collections_delta
                        and projection.collections_dirty_version
                        > projection.collections_pushed_version
                    ):
                        wait = self.COLLECTIONS_MIN_INTERVAL_S - (
                            time.time() - projection.collections_pushed_at
                        )
                        collections_wait = max(wait, 0.0)

            if retry_new_request:
                loop = self._dispatcher_loop or asyncio.get_running_loop()
                if not loop.is_closed():
                    loop.call_soon_threadsafe(self._schedule_debounce_on_loop, identity)

        # More dirties accumulated during push; schedule another coalesced push.
        # IMPORTANT: this must not run from inside the `finally` block (a `return` in
        # `finally` can swallow exceptions from the push task).
        try:
            loop = self._dispatcher_loop or asyncio.get_running_loop()
        except RuntimeError:
            return
        if loop.is_closed():
            return

        if follow_up:
            # Streaming content: push again right away. Never let the collections
            # rate cap delay a log push -- that turns a live answer into two
            # frames per turn.
            ws_debug(
                f"[StateMonitor] follow_up_push namespace={namespace} sid={sid} dirty={dirty_version} pushed={pushed_version}"
            )
            loop.call_soon_threadsafe(self._schedule_debounce_on_loop, identity)
            return

        if collections_wait > 0:
            # Only the throttled collections remain: deliver them once the cap
            # allows it instead of waiting for the next log item.
            loop.call_soon_threadsafe(
                loop.call_later,
                collections_wait,
                self._schedule_debounce_on_loop,
                identity,
            )

    # Testing hook: keep argument surface stable for future extensions
    def _debug_state(self) -> dict[str, Any]:  # pragma: no cover - helper
        with self._lock:
            return {
                "identities": list(self._projections.keys()),
                "handles": list(self._debounce_handles.keys()),
            }


# Store singleton in a mutable container to avoid `global` assignment warnings while
# keeping a simple module-level accessor API.
_STATE_MONITOR_HOLDER: dict[str, StateMonitor | None] = {"monitor": None}
_STATE_MONITOR_LOCK = threading.RLock()


def get_state_monitor() -> StateMonitor:
    with _STATE_MONITOR_LOCK:
        monitor = _STATE_MONITOR_HOLDER.get("monitor")
        if monitor is None:
            monitor = StateMonitor()
            _STATE_MONITOR_HOLDER["monitor"] = monitor
        return monitor


def _reset_state_monitor_for_testing() -> None:  # pragma: no cover - helper
    with _STATE_MONITOR_LOCK:
        _STATE_MONITOR_HOLDER["monitor"] = None

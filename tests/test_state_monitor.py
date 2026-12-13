import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def test_state_monitor_batching_stays_below_response_stream_cadence() -> None:
    from helpers.state_monitor import StateMonitor

    assert StateMonitor().debounce_seconds == 0.025


@pytest.mark.asyncio
async def test_state_monitor_debounce_coalesces_without_postponing_and_cleanup_cancels_pending():
    from helpers.state_monitor import StateMonitor
    from helpers.state_snapshot import StateRequestV1

    namespace = "/ws"
    monitor = StateMonitor(debounce_seconds=10.0)
    monitor.register_sid(namespace, "sid-1")
    monitor.bind_manager(type("FakeManager", (), {"_dispatcher_loop": None})())
    monitor.update_projection(
        namespace,
        "sid-1",
        request=StateRequestV1(context=None, log_from=0, notifications_from=0, timezone="UTC"),
        seq_base=1,
    )

    monitor.mark_dirty(namespace, "sid-1")
    first = monitor._debounce_handles[(namespace, "sid-1")]

    monitor.mark_dirty(namespace, "sid-1")
    second = monitor._debounce_handles[(namespace, "sid-1")]

    # Throttled coalescing: subsequent dirties keep the scheduled push instead of postponing it.
    assert first is second
    assert not second.cancelled()

    monitor.unregister_sid(namespace, "sid-1")
    assert second.cancelled()
    assert (namespace, "sid-1") not in monitor._debounce_handles


@pytest.mark.asyncio
async def test_state_monitor_namespace_identity_prevents_cross_namespace_state_push(monkeypatch) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from helpers.state_monitor import StateMonitor
    from helpers.state_snapshot import StateRequestV1

    loop = asyncio.get_running_loop()
    push_ready = asyncio.Event()
    captured: list[tuple[str, str]] = []

    async def _emit_to(namespace: str, sid: str, event_type: str, _payload: object, **_kwargs):
        if event_type == "state_push":
            captured.append((namespace, sid))
            push_ready.set()

    class FakeManager:
        def __init__(self):
            self._dispatcher_loop = loop
            self.emit_to = AsyncMock(side_effect=_emit_to)

    monitor = StateMonitor(debounce_seconds=0.0)
    manager = FakeManager()
    monitor.bind_manager(manager, handler_id="tester")

    sid = "shared-sid"
    ns_a = "/a"
    ns_b = "/b"
    monitor.register_sid(ns_a, sid)
    monitor.register_sid(ns_b, sid)
    monitor.update_projection(
        ns_a,
        sid,
        request=StateRequestV1(context=None, log_from=0, notifications_from=0, timezone="UTC"),
        seq_base=1,
    )
    monitor.update_projection(
        ns_b,
        sid,
        request=StateRequestV1(context=None, log_from=0, notifications_from=0, timezone="UTC"),
        seq_base=1,
    )

    async def _fake_snapshot(**_kwargs):
        return {
            "log_version": 0,
            "notifications_version": 0,
            "logs": [],
            "contexts": [],
            "tasks": [],
            "notifications": [],
        }

    # Patch build_snapshot used by StateMonitor so this test stays lightweight.
    monkeypatch.setattr("helpers.state_monitor.build_snapshot_from_request", _fake_snapshot)

    monitor.mark_dirty(ns_a, sid, reason="test")
    await asyncio.wait_for(push_ready.wait(), timeout=1.0)

    assert captured
    assert all(ns == ns_a for ns, _ in captured)


@pytest.mark.asyncio
async def test_collection_delta_tracks_full_and_stream_dirty_waves(monkeypatch) -> None:
    import asyncio

    import helpers.state_monitor as state_monitor_module
    from helpers.state_monitor import StateMonitor
    from helpers.state_snapshot import StateRequestV1

    namespace = "/ws"
    sid = "sid-delta"
    identity = (namespace, sid)
    include_calls: list[bool] = []
    emitted: list[dict] = []

    async def fake_snapshot(*, request, include_collections=True):
        include_calls.append(include_collections)
        return {
            "deselect_chat": False,
            "context": request.context or "",
            "contexts": [] if include_collections else None,
            "tasks": [] if include_collections else None,
            "logs": [],
            "log_guid": "guid",
            "log_version": request.log_from,
            "log_progress": "",
            "log_progress_active": False,
            "turn_active": False,
            "paused": False,
            "notifications": [],
            "notifications_guid": "notifications",
            "notifications_version": request.notifications_from,
        }

    class FakeManager:
        def __init__(self, loop):
            self._dispatcher_loop = loop

        async def emit_to(self, _namespace, _sid, _event_type, payload, **_kwargs):
            emitted.append(payload["snapshot"])

    monitor = StateMonitor(debounce_seconds=60.0)
    monitor.bind_manager(FakeManager(asyncio.get_running_loop()))
    monitor.register_sid(namespace, sid)
    monitor.update_projection(
        namespace,
        sid,
        request=StateRequestV1(
            context="ctx",
            log_from=0,
            notifications_from=0,
            timezone="UTC",
            collections_delta=True,
        ),
        seq_base=1,
    )
    monkeypatch.setattr(
        state_monitor_module,
        "build_snapshot_from_request",
        fake_snapshot,
    )

    async def flush() -> None:
        handle = monitor._debounce_handles.pop(identity)
        handle.cancel()
        await monitor._flush_push(identity)

    monitor.mark_dirty(namespace, sid, include_collections=False)
    await flush()

    monitor.mark_dirty(namespace, sid, include_collections=False)
    monitor.mark_dirty(namespace, sid, include_collections=True)
    await flush()

    monitor.update_projection(
        namespace,
        sid,
        request=StateRequestV1(
            context="ctx",
            log_from=0,
            notifications_from=0,
            timezone="UTC",
        ),
        seq_base=1,
    )
    monitor.mark_dirty(namespace, sid, include_collections=False)
    await flush()

    assert include_calls == [False, True, True]
    assert emitted[0]["contexts"] is None
    assert emitted[0]["tasks"] is None
    assert emitted[1]["contexts"] == []
    assert emitted[2]["contexts"] == []


@pytest.mark.asyncio
async def test_log_reset_forces_a_full_window_push(monkeypatch) -> None:
    """After `log.reset()` the client cursor belongs to the old log.

    Compaction resets the chat log: a new guid and item numbering restarting at
    0. An incremental push (`log_from` = old version) would serialize an empty
    window and the WebUI would keep a half-rendered answer until the chat is
    reopened. The push must switch to a full window instead.
    """
    import asyncio

    import helpers.state_monitor as state_monitor_module
    from helpers.state_monitor import StateMonitor
    from helpers.state_snapshot import StateRequestV1

    namespace, sid = "/ws", "sid-reset"
    identity = (namespace, sid)
    requests: list[int] = []
    emitted: list[dict] = []

    class FakeContext:
        class Log:
            guid = "guid-new"

        log = Log()

    class FakeAgentContext:
        @staticmethod
        def get(_ctxid):
            return FakeContext()

    monkeypatch.setattr("agent.AgentContext", FakeAgentContext, raising=False)

    async def fake_snapshot(*, request, include_collections=True):
        requests.append(request.log_from)
        logs = [] if request.log_from else [{"no": 0, "type": "response", "content": "hi"}]
        return {
            "deselect_chat": False,
            "context": request.context or "",
            "contexts": [] if include_collections else None,
            "tasks": [] if include_collections else None,
            "logs": logs,
            "log_guid": FakeContext.Log.guid,
            "log_version": 1 if request.log_from else 4,
            "log_start": 0,
            "log_progress": "",
            "log_progress_active": False,
            "turn_active": False,
            "paused": False,
            "notifications": [],
            "notifications_guid": "n",
            "notifications_version": 0,
        }

    class FakeManager:
        def __init__(self, loop):
            self._dispatcher_loop = loop

        async def emit_to(self, _namespace, _sid, _event_type, payload, **_kwargs):
            emitted.append(payload["snapshot"])

    monitor = StateMonitor(debounce_seconds=60.0)
    monitor.bind_manager(FakeManager(asyncio.get_running_loop()))
    monitor.register_sid(namespace, sid)
    monitor.update_projection(
        namespace,
        sid,
        request=StateRequestV1(
            context="ctx-reset", log_from=600, notifications_from=0, timezone="UTC"
        ),
        seq_base=1,
    )
    monkeypatch.setattr(state_monitor_module, "build_snapshot_from_request", fake_snapshot)

    # The projection has never seen this log: first push records the guid.
    monitor.mark_dirty(namespace, sid)
    await monitor._flush_push(identity)
    assert monitor._projections[identity].log_guid == "guid-new"

    # Reset the log guid, then push again: the request must be rebuilt from 0.
    monkeypatch.setattr(FakeContext.Log, "guid", "guid-next", raising=False)
    monitor.mark_dirty(namespace, sid)
    await monitor._flush_push(identity)

    assert requests[-1] == 0
    assert emitted[-1]["logs"], "reset push must carry a full window"
    assert monitor._projections[identity].log_guid == "guid-next"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["replace", "remove", "request", "same_request"])
async def test_flush_push_retries_when_projection_changes_while_guid_is_captured(monkeypatch, change) -> None:
    from helpers import state_monitor as monitor_module
    from helpers.state_monitor import ConnectionProjection, StateMonitor
    from helpers.state_snapshot import StateRequestV1

    monitor = StateMonitor(debounce_seconds=10.0)
    monitor.register_sid("/ws", "race")
    identity = ("/ws", "race")
    old_request = StateRequestV1("ctx", 0, 0, "UTC", collections_delta=True)
    monitor.update_projection("/ws", "race", request=old_request, seq_base=7)
    projection = monitor._projections[identity]
    projection.log_guid = "guid-old"
    emitted: list[dict] = []
    built: list[StateRequestV1] = []

    class Manager:
        _dispatcher_loop = None

        async def emit_to(self, namespace, sid, event, payload, **kwargs):
            emitted.append(payload)

    monitor.bind_manager(Manager())
    original_capture = monitor._log_guid_for_context_id
    replaced = {"done": False}

    def racing_capture(context_id):
        if not replaced["done"]:
            replaced["done"] = True
            if change == "replace":
                monitor._projections[identity] = ConnectionProjection(
                    namespace="/ws", sid="race"
                )
            elif change == "remove":
                monitor._projections.pop(identity)
            elif change == "same_request":
                monitor.update_projection(*identity, request=old_request, seq_base=8)
            else:
                monitor.update_projection("/ws", "race", request=StateRequestV1("new", 0, 0, "UTC"), seq_base=8)
        return original_capture(context_id)

    async def fake_build_snapshot(request, include_collections=False):
        built.append(request)
        return {"log_guid": "guid-new"}

    monkeypatch.setattr(monitor, "_log_guid_for_context_id", racing_capture)
    monkeypatch.setattr(
        monitor_module, "build_snapshot_from_request", fake_build_snapshot
    )

    await monitor._flush_push(identity)
    assert replaced["done"]
    assert built == []
    assert emitted == []


@pytest.mark.asyncio
async def test_flush_push_tracks_reset_before_await_and_normal_push(monkeypatch) -> None:
    from helpers import state_monitor as monitor_module
    from helpers.state_monitor import StateMonitor
    from helpers.state_snapshot import StateRequestV1

    monitor = StateMonitor(debounce_seconds=10.0)
    monitor.register_sid("/ws", "reset")
    identity = ("/ws", "reset")
    request = StateRequestV1("ctx", 5, 0, "UTC", collections_delta=True)
    monitor.update_projection("/ws", "reset", request=request, seq_base=3)
    projection = monitor._projections[identity]
    projection.log_guid = "guid-old"
    emitted: list[dict] = []
    requests: list[StateRequestV1] = []

    class Manager:
        _dispatcher_loop = None

        async def emit_to(self, namespace, sid, event, payload, **kwargs):
            emitted.append(payload)

    async def fake_build_snapshot(request, include_collections=False):
        requests.append(request)
        return {"log_guid": "guid-next", "logs": []}

    monitor.bind_manager(Manager())
    monkeypatch.setattr(monitor, "_log_guid_for_context_id", lambda _context_id: "guid-next")
    monkeypatch.setattr(
        monitor_module, "build_snapshot_from_request", fake_build_snapshot
    )

    await monitor._flush_push(identity)
    assert requests and requests[0].log_from == 0
    assert projection.log_guid == "guid-next"
    assert projection.request is not None and projection.request.log_from == 0
    assert emitted and emitted[0]["seq"] == 4

    # A normal push after the reset must not be bounced by the stale original cursor.
    requests.clear()
    emitted.clear()
    monkeypatch.setattr(monitor, "_log_guid_for_context_id", lambda _context_id: "guid-next")

    async def normal_snapshot(request, include_collections=False):
        requests.append(request)
        return {"log_guid": "guid-next", "logs": []}

    monkeypatch.setattr(monitor_module, "build_snapshot_from_request", normal_snapshot)
    await monitor._flush_push(identity)
    assert requests and requests[0].log_from == 0
    assert emitted and emitted[0]["seq"] == 5


@pytest.mark.asyncio
async def test_flush_preserves_collection_dirty_during_snapshot(monkeypatch):
    import asyncio
    from helpers import state_monitor as module
    from helpers.state_monitor import StateMonitor
    from helpers.state_snapshot import StateRequestV1

    monitor = StateMonitor(debounce_seconds=30)
    identity = ("/ws", "race")
    monitor.register_sid(*identity)
    monitor.update_projection(*identity, request=StateRequestV1(None, 0, 0, "UTC", collections_delta=True), seq_base=1)
    projection = monitor._projections[identity]
    projection.dirty_version = projection.collections_dirty_version = 1
    started, resume = asyncio.Event(), asyncio.Event()
    class Manager:
        _dispatcher_loop = None
        async def emit_to(self, *args, **kwargs):
            pass
    async def build(*, request, include_collections):
        assert include_collections
        started.set()
        await resume.wait()
        return {"logs": [], "contexts": ["old"], "tasks": []}
    monitor.bind_manager(Manager())
    monkeypatch.setattr(module, "build_snapshot_from_request", build)
    task = asyncio.create_task(monitor._flush_push(identity))
    await started.wait()
    monitor._mark_dirty_on_loop(identity, include_collections=True)
    resume.set()
    await task
    assert projection.collections_dirty_version == 2
    assert projection.collections_pushed_version == 1
    monitor.unregister_sid(*identity)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["replace", "remove", "request", "same_request"])
async def test_reset_snapshot_does_not_emit_after_projection_changes(monkeypatch, change):
    import asyncio
    from helpers import state_monitor as module
    from helpers.state_monitor import ConnectionProjection, StateMonitor
    from helpers.state_snapshot import StateRequestV1

    monitor = StateMonitor()
    identity = ("/ws", "sid")
    monitor.register_sid(*identity)
    monitor.update_projection(*identity, request=StateRequestV1("ctx", 10, 0, "UTC"), seq_base=1)
    monitor._projections[identity].log_guid = "old"
    started, resume = asyncio.Event(), asyncio.Event()
    emissions = []
    class Manager:
        _dispatcher_loop = None
        async def emit_to(self, *args, **kwargs):
            emissions.append(args)
    async def build(*, request, include_collections):
        assert request.log_from == 0
        started.set()
        await resume.wait()
        return {"log_guid": "new", "logs": []}
    monitor.bind_manager(Manager())
    monkeypatch.setattr(monitor, "_log_guid_for_context_id", lambda _: "new")
    monkeypatch.setattr(module, "build_snapshot_from_request", build)
    task = asyncio.create_task(monitor._flush_push(identity))
    await started.wait()
    if change == "replace":
        monitor._projections[identity] = ConnectionProjection(*identity)
    elif change == "remove":
        monitor.unregister_sid(*identity)
    elif change == "same_request":
        monitor.update_projection(*identity, request=StateRequestV1("ctx", 10, 0, "UTC"), seq_base=5)
    else:
        monitor.update_projection(*identity, request=StateRequestV1("new-context", 4, 0, "UTC"), seq_base=5)
    resume.set()
    await task
    assert emissions == []


def _synthetic_snapshot_contexts(monkeypatch):
    from types import SimpleNamespace
    from helpers import state_snapshot
    from helpers.log import Log

    contexts = {}
    for name in ("old", "latest"):
        log = Log()
        log.log(type="info", content=f"{name} row")
        contexts[name] = SimpleNamespace(id=name, log=log, paused=False, _turn_state="ended")
    monkeypatch.setattr(state_snapshot.AgentContext, "get", staticmethod(contexts.get))
    monkeypatch.setattr(state_snapshot.AgentContext, "all", staticmethod(lambda: []))
    monkeypatch.setattr(state_snapshot, "_prune_missing_saved_contexts", lambda: None)
    return contexts


@pytest.mark.asyncio
@pytest.mark.parametrize("race,fail", [(False, False), (True, False), (True, True)])
async def test_state_request_during_snapshot_build_delivers_latest_snapshot(monkeypatch, race, fail):
    import asyncio
    from helpers import state_monitor as module
    from tests.test_state_sync_handler import _create_manager_with_socketio, NAMESPACE

    manager, handler, socketio = await _create_manager_with_socketio()
    _synthetic_snapshot_contexts(monkeypatch)
    monitor = module.get_state_monitor()
    monitor.debounce_seconds = 0
    started, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_build = module.build_snapshot_from_request

    async def held_build(**kwargs):
        if not started.is_set():
            started.set()
            await release.wait()
            if fail:
                raise ValueError("synthetic build failure")
        return await real_build(**kwargs)

    monkeypatch.setattr(module, "build_snapshot_from_request", held_build)
    envelopes = []

    async def emit(event_type, envelope, **kwargs):
        if event_type == "state_push":
            envelopes.append(envelope)
            delivered.set()

    socketio.emit.side_effect = emit
    payload = {"context": "old", "log_from": 0, "notifications_from": 0, "timezone": "UTC"}
    try:
        await handler.process("state_request", payload, "sid-1")
        await asyncio.wait_for(started.wait(), 2)
        old_task = monitor._push_tasks[(NAMESPACE, "sid-1")]
        if race:
            await handler.process("state_request", {**payload, "context": "latest"}, "sid-1")
        release.set()
        if fail:
            with pytest.raises(ValueError, match="synthetic build failure"):
                await old_task
        await asyncio.wait_for(delivered.wait(), 1)
        await asyncio.sleep(0.05)
        assert [envelope["data"]["seq"] for envelope in envelopes] == [2]
        snapshot = envelopes[0]["data"]["snapshot"]
        expected = "latest" if race else "old"
        assert snapshot["context"] == expected
        assert [row["content"] for row in snapshot["logs"]] == [f"{expected} row"]
    finally:
        release.set()
        await handler.on_disconnect("sid-1")
        await manager.handle_disconnect(NAMESPACE, "sid-1")


@pytest.mark.asyncio
async def test_failed_current_generation_is_not_retried(monkeypatch):
    import asyncio
    from helpers import state_monitor as module
    from tests.test_state_sync_handler import _create_manager_with_socketio, NAMESPACE

    manager, handler, _ = await _create_manager_with_socketio()
    monitor = module.get_state_monitor()
    monitor.debounce_seconds = 0
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def failing_build(**kwargs):
        calls.append(1)
        started.set()
        await release.wait()
        raise ValueError("synthetic build failure")

    monkeypatch.setattr(module, "build_snapshot_from_request", failing_build)
    payload = {"context": None, "log_from": 0, "notifications_from": 0, "timezone": "UTC"}
    try:
        await handler.process("state_request", payload, "sid-1")
        await asyncio.wait_for(started.wait(), 2)
        task = monitor._push_tasks[(NAMESPACE, "sid-1")]
        release.set()
        with pytest.raises(ValueError, match="synthetic build failure"):
            await task
        await asyncio.sleep(0.05)
        assert calls == [1]
    finally:
        release.set()
        await handler.on_disconnect("sid-1")
        await manager.handle_disconnect(NAMESPACE, "sid-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
async def test_inflight_disconnect_does_not_corrupt_new_projection(monkeypatch, replace):
    import asyncio
    from helpers import state_monitor as module
    from tests.test_state_sync_handler import _create_manager_with_socketio, NAMESPACE

    manager, handler, socketio = await _create_manager_with_socketio()
    _synthetic_snapshot_contexts(monkeypatch)
    monitor = module.get_state_monitor()
    monitor.debounce_seconds = 0
    started, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_build = module.build_snapshot_from_request

    async def held_build(**kwargs):
        if not started.is_set():
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
        return await real_build(**kwargs)

    monkeypatch.setattr(module, "build_snapshot_from_request", held_build)
    envelopes = []

    async def emit(event_type, envelope, **kwargs):
        if event_type == "state_push":
            envelopes.append(envelope)
            delivered.set()

    socketio.emit.side_effect = emit
    payload = {"context": "old", "log_from": 0, "notifications_from": 0, "timezone": "UTC"}
    try:
        await handler.process("state_request", payload, "sid-1")
        await asyncio.wait_for(started.wait(), 2)
        await handler.on_disconnect("sid-1")
        await manager.handle_disconnect(NAMESPACE, "sid-1")
        if replace:
            await manager.handle_connect(NAMESPACE, "sid-1")
            await handler.on_connect("sid-1")
            await handler.process("state_request", {**payload, "context": "latest"}, "sid-1")
            await asyncio.wait_for(delivered.wait(), 2)
        release.set()
        await asyncio.sleep(0.05)
        assert [envelope["data"]["seq"] for envelope in envelopes] == ([2] if replace else [])
        if replace:
            snapshot = envelopes[0]["data"]["snapshot"]
            assert snapshot["context"] == "latest"
            assert [row["content"] for row in snapshot["logs"]] == ["latest row"]
    finally:
        release.set()
        if replace:
            await handler.on_disconnect("sid-1")
            await manager.handle_disconnect(NAMESPACE, "sid-1")

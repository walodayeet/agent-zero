from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import persist_chat


@pytest.mark.parametrize("ctxid", [None, "", "   "])
def test_chat_deletion_rejects_empty_context_ids(ctxid) -> None:
    with pytest.raises(ValueError, match="context id must not be empty"):
        persist_chat.remove_chat(ctxid)
    with pytest.raises(ValueError, match="context id must not be empty"):
        persist_chat.remove_msg_files(ctxid)


@pytest.fixture
def lifecycle_storage(monkeypatch, tmp_path):
    from agent import AgentContext
    from helpers import persist_chat, extension
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *args, **kwargs: None)
    monkeypatch.setattr(persist_chat, "CHATS_FOLDER", str(tmp_path / "chats"))
    monkeypatch.setattr(persist_chat, "_chat_index_path", lambda: str(tmp_path / "index.json"))
    monkeypatch.setattr(persist_chat, "_INDEX_META_CACHE", None)
    monkeypatch.setattr(persist_chat, "_purge_lcm_session", lambda _: None)
    monkeypatch.setattr(persist_chat, "_delete_provider_response_ids", lambda _: None)
    yield tmp_path
    with AgentContext._contexts_lock:
        for ctxid in ("victim", "other"):
            AgentContext._contexts.pop(ctxid, None)


def _context(ctxid, name):
    from agent import AgentContext
    from initialize import initialize_agent
    return AgentContext(config=initialize_agent(), id=ctxid, name=name)


def _assert_missing(ctxid):
    from agent import AgentContext
    assert not persist_chat.chat_file_exists(ctxid)
    assert ctxid not in persist_chat._read_chat_index()["entries"]
    assert all(row["id"] != ctxid for row in persist_chat.indexed_chat_outputs())
    assert AgentContext.get(ctxid) is None


def test_inflight_save_finishes_before_delete_and_unrelated_progress(monkeypatch, lifecycle_storage):
    import threading
    context = _context("victim", "old")
    other = _context("other", "other")
    entered, release = threading.Event(), threading.Event()
    real_serialize = persist_chat._serialize_context
    def block(ctx):
        if ctx is context:
            entered.set()
            assert release.wait(5)
        return real_serialize(ctx)
    monkeypatch.setattr(persist_chat, "_serialize_context", block)
    saver = threading.Thread(target=persist_chat.save_tmp_chat, args=(context,))
    saver.start()
    assert entered.wait(5)
    from concurrent.futures import ThreadPoolExecutor
    attempted = threading.Event()
    real_get_state = persist_chat._lifecycle_state
    def observe(ctxid):
        if ctxid == context.id and threading.current_thread() is not saver:
            attempted.set()
        return real_get_state(ctxid)
    monkeypatch.setattr(persist_chat, "_lifecycle_state", observe)
    executor = ThreadPoolExecutor(max_workers=1)
    deletion = executor.submit(persist_chat.delete_chat, context.id, context)
    assert attempted.wait(5)
    persist_chat.save_tmp_chat(other)
    assert persist_chat.chat_file_exists(other.id)
    release.set()
    saver.join(5)
    assert not saver.is_alive()
    assert deletion.result(timeout=5) is True
    executor.shutdown(wait=True)
    _assert_missing(context.id)
    persist_chat.save_tmp_chat(context)
    _assert_missing(context.id)


def test_stale_delete_cannot_remove_replacement(lifecycle_storage):
    old = _context("victim", "old")
    new = _context("victim", "new")
    persist_chat.save_tmp_chat(new)
    assert persist_chat.delete_chat(old.id, old) is False
    persist_chat.save_tmp_chat(old)
    import json
    assert json.loads(Path(persist_chat._get_chat_file_path(new.id)).read_text())["name"] == "new"
    assert persist_chat._read_chat_index()["entries"][new.id]["meta"]["name"] == "new"


@pytest.mark.asyncio
async def test_cancelled_async_save_still_fenced(monkeypatch, lifecycle_storage):
    import asyncio
    import threading
    context = _context("victim", "old")
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    real_serialize = persist_chat._serialize_context
    def block(ctx):
        entered.set()
        assert release.wait(5)
        try:
            return real_serialize(ctx)
        finally:
            finished.set()
    monkeypatch.setattr(persist_chat, "_serialize_context", block)
    task = asyncio.create_task(persist_chat.save_tmp_chat_async(context))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    delete = asyncio.create_task(asyncio.to_thread(persist_chat.delete_chat, context.id, context))
    release.set()
    assert await asyncio.to_thread(finished.wait, 5)
    assert await delete is True
    _assert_missing(context.id)


def test_load_started_before_delete_cannot_publish_stale_context(monkeypatch, lifecycle_storage):
    import threading
    from agent import AgentContext
    context = _context("victim", "old")
    persist_chat.save_tmp_chat(context)
    AgentContext.remove(context.id)
    started, release = threading.Event(), threading.Event()
    real_deserialize = persist_chat._deserialize_context
    def deserialize(data, *, register):
        assert not register
        started.set()
        assert release.wait(5)
        return real_deserialize(data, register=register)
    monkeypatch.setattr(persist_chat, "_deserialize_context", deserialize)
    result = []
    loader = threading.Thread(target=lambda: result.append(persist_chat.load_chat(context.id)))
    loader.start()
    assert started.wait(5)
    assert persist_chat.delete_chat(context.id, None)
    release.set()
    loader.join(5)
    assert not loader.is_alive()
    assert result == [None]
    _assert_missing(context.id)


def test_replacement_during_reset_preserves_registry_and_storage(lifecycle_storage):
    from agent import AgentContext
    old = _context("victim", "old")
    other = _context("other", "other")
    def reset():
        with pytest.raises(persist_chat.LifecycleConflict):
            _context("victim", "new")
        persist_chat.save_tmp_chat(other)
        assert persist_chat.chat_file_exists(other.id)
    old.reset = reset
    assert persist_chat.delete_chat(old.id, old, reset=True) is True
    new = _context("victim", "new")
    persist_chat.save_tmp_chat(new)
    assert AgentContext.get(new.id) is new
    import json
    assert json.loads(Path(persist_chat._get_chat_file_path(new.id)).read_text())["name"] == "new"
    assert persist_chat._read_chat_index()["entries"][new.id]["meta"]["name"] == "new"


def test_stale_delete_skips_reset_and_remove_hooks(monkeypatch, lifecycle_storage):
    old, new = _context("victim", "old"), _context("victim", "new")
    called = []
    old.reset = lambda: called.append("reset")
    from agent import AgentContext
    monkeypatch.setattr(AgentContext, "remove", lambda *args, **kwargs: called.append("remove"))
    assert persist_chat.delete_chat(old.id, old, reset=True) is False
    assert called == []


@pytest.mark.asyncio
async def test_remove_api_reports_failed_directory_deletion(monkeypatch, lifecycle_storage):
    from api.chat_remove import RemoveChat
    from helpers.task_scheduler import TaskScheduler
    from unittest.mock import AsyncMock, MagicMock
    from agent import AgentContext

    context = _context("victim", "old")
    context.log.log(type="user", heading="User message", content="durable synthetic message")
    persist_chat.save_tmp_chat(context)
    from pathlib import Path
    chat_file = Path(persist_chat._get_chat_file_path(context.id))
    before = chat_file.read_bytes()
    scheduler = MagicMock()
    scheduler.reload = AsyncMock()
    scheduler.get_tasks_by_context_id.return_value = []
    monkeypatch.setattr(TaskScheduler, "get", lambda: scheduler)
    from helpers import state_monitor_integration
    monkeypatch.setattr(state_monitor_integration, "mark_dirty_all", lambda **kwargs: None)
    purged = []
    monkeypatch.setattr(persist_chat, "_purge_lcm_session", purged.append)
    with monkeypatch.context() as patch:
        patch.setattr(persist_chat.files, "delete_dir", lambda path: None)
        with pytest.raises(OSError):
            await RemoveChat.__new__(RemoveChat).process({"context": context.id}, None)
    assert purged == []
    assert persist_chat.chat_file_exists(context.id)
    recovered = AgentContext.resolve(context.id)
    assert recovered is not None and recovered is not context
    assert recovered.name == "old"
    assert any(item.content == "durable synthetic message" for item in recovered.log.logs)
    assert chat_file.read_bytes() == before
    assert context.id in persist_chat.refresh_chat_index()["entries"]
    assert await RemoveChat.__new__(RemoveChat).process({"context": context.id}, None) == {"message": "Context removed."}
    assert purged == [context.id]
    _assert_missing(context.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("cold", [False, True])
async def test_remove_api_index_failure_leaves_deleted_chat_unreachable(monkeypatch, lifecycle_storage, cold):
    from api.chat_remove import RemoveChat
    from helpers.task_scheduler import TaskScheduler
    from unittest.mock import AsyncMock, MagicMock
    from agent import AgentContext

    context = _context("victim", "old")
    other = _context("other", "unrelated")
    context.reset = lambda: None
    persist_chat.save_tmp_chat(context)
    persist_chat.save_tmp_chat(other)
    scheduler = MagicMock()
    scheduler.reload = AsyncMock()
    scheduler.get_tasks_by_context_id.return_value = []
    monkeypatch.setattr(TaskScheduler, "get", lambda: scheduler)
    from helpers import state_monitor_integration
    monkeypatch.setattr(state_monitor_integration, "mark_dirty_all", lambda **kwargs: None)
    assert {row["id"] for row in persist_chat.indexed_chat_outputs()} == {context.id, other.id}
    if cold:
        monkeypatch.setattr(persist_chat, "_INDEX_META_CACHE", None)
    with monkeypatch.context() as patch:
        patch.setattr(persist_chat, "_write_chat_index", lambda _: (_ for _ in ()).throw(OSError("index failure")))
        with pytest.raises(OSError, match="index failure"):
            await RemoveChat.__new__(RemoveChat).process({"context": context.id}, None)
    assert not persist_chat.chat_file_exists(context.id)
    assert AgentContext.resolve(context.id) is None
    assert AgentContext.resolve(other.id) is other
    assert {row["id"] for row in persist_chat.indexed_chat_outputs()} == {other.id}
    assert await RemoveChat.__new__(RemoveChat).process({"context": context.id}, None) == {"message": "Context removed."}
    assert context.id not in persist_chat.refresh_chat_index()["entries"]
    assert other.id in persist_chat.refresh_chat_index()["entries"]


@pytest.mark.asyncio
async def test_remove_api_reports_partial_directory_residue(monkeypatch, lifecycle_storage):
    from api.chat_remove import RemoveChat
    from helpers.task_scheduler import TaskScheduler
    from unittest.mock import AsyncMock, MagicMock
    from pathlib import Path
    from agent import AgentContext

    context = _context("victim", "old")
    context.reset = lambda: None
    persist_chat.save_tmp_chat(context)
    scheduler = MagicMock()
    scheduler.reload = AsyncMock()
    scheduler.get_tasks_by_context_id.return_value = []
    monkeypatch.setattr(TaskScheduler, "get", lambda: scheduler)
    from helpers import state_monitor_integration
    monkeypatch.setattr(state_monitor_integration, "mark_dirty_all", lambda **kwargs: None)
    assert any(row["id"] == context.id for row in persist_chat.indexed_chat_outputs())
    def partial(path):
        Path(persist_chat._get_chat_file_path(context.id)).unlink()
    with monkeypatch.context() as patch:
        patch.setattr(persist_chat.files, "delete_dir", partial)
        with pytest.raises(OSError, match="Failed to delete chat directory"):
            await RemoveChat.__new__(RemoveChat).process({"context": context.id}, None)
    assert not persist_chat.chat_file_exists(context.id)
    assert AgentContext.resolve(context.id) is None
    assert all(row["id"] != context.id for row in persist_chat.indexed_chat_outputs())
    assert context.id not in persist_chat._read_chat_index()["entries"]
    assert await RemoveChat.__new__(RemoveChat).process({"context": context.id}, None) == {"message": "Context removed."}
    _assert_missing(context.id)


@pytest.mark.asyncio
async def test_remove_api_deletes_saved_context(monkeypatch, lifecycle_storage):
    from api.chat_remove import RemoveChat
    from helpers.task_scheduler import TaskScheduler
    from unittest.mock import AsyncMock, MagicMock
    context = _context("victim", "old")
    context.reset = lambda: None
    persist_chat.save_tmp_chat(context)
    scheduler = MagicMock()
    scheduler.reload = AsyncMock()
    scheduler.get_tasks_by_context_id.return_value = []
    monkeypatch.setattr(TaskScheduler, "get", lambda: scheduler)
    from helpers import state_monitor_integration
    monkeypatch.setattr(state_monitor_integration, "mark_dirty_all", lambda **kwargs: None)
    response = await RemoveChat.__new__(RemoveChat).process({"context": context.id}, None)
    assert response == {"message": "Context removed."}
    _assert_missing(context.id)


def test_mismatched_embedded_id_is_not_published(lifecycle_storage):
    from agent import AgentContext
    import json
    path = Path(persist_chat._get_chat_file_path("victim"))
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"id": "other"}))
    assert persist_chat.load_chat("victim") is None
    assert AgentContext.get("victim") is None
    assert AgentContext.get("other") is None


def test_bulk_load_replaces_registered_context(monkeypatch, lifecycle_storage):
    from agent import AgentContext
    import json
    context = _context("victim", "resident")
    persist_chat.save_tmp_chat(context)
    path = Path(persist_chat._get_chat_file_path(context.id))
    data = json.loads(path.read_text())
    data["name"] = "restored"
    path.write_text(json.dumps(data))
    monkeypatch.setattr(persist_chat, "_convert_v080_chats", lambda: None)
    assert persist_chat.load_tmp_chats() == [context.id]
    restored = AgentContext.get(context.id)
    assert restored is not context
    assert restored.name == "restored"
    persist_chat.save_tmp_chat(context)
    assert json.loads(path.read_text())["name"] == "restored"


def test_bulk_reload_does_not_publish_after_delete(monkeypatch, lifecycle_storage):
    import threading
    context = _context("victim", "resident")
    persist_chat.save_tmp_chat(context)
    monkeypatch.setattr(persist_chat, "_convert_v080_chats", lambda: None)
    started, release = threading.Event(), threading.Event()
    original = persist_chat._deserialize_context
    def blocked(data, *, register):
        started.set()
        assert release.wait(5)
        return original(data, register=register)
    monkeypatch.setattr(persist_chat, "_deserialize_context", blocked)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as pool:
        loading = pool.submit(persist_chat.load_tmp_chats)
        assert started.wait(5)
        assert persist_chat.delete_chat(context.id, context)
        release.set()
        assert loading.result(timeout=5) == []
    _assert_missing(context.id)


@pytest.mark.asyncio
async def test_connector_propagates_delete_conflict(monkeypatch, lifecycle_storage):
    from plugins._a0_connector.api.v1 import chat_delete
    old = _context("victim", "old")
    lifecycle = persist_chat.begin_lifecycle(old.id, old)
    try:
        handler = chat_delete.ChatDelete.__new__(chat_delete.ChatDelete)
        handler.app = None
        handler.thread_lock = None
        response = await handler.process({"context_id": old.id}, None)
        assert response.status_code == 409
        from agent import AgentContext
        assert AgentContext.get(old.id) is old
    finally:
        persist_chat.end_lifecycle(lifecycle)

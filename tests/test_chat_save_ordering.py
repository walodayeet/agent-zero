import asyncio
from types import SimpleNamespace

import pytest

from helpers import persist_chat
from agent import AgentContextType


class _FakeContext:
    def __init__(self, ctxid, ctype=AgentContextType.USER):
        self.id = ctxid
        self.type = ctype


@pytest.mark.asyncio
async def test_concurrent_saves_for_one_context_serialize_in_order(monkeypatch):
    calls = []
    release = asyncio.Event()

    def fake_save(context):
        calls.append(context.id)
        # First write blocks until released, simulating slow disk fsync.
        if len(calls) == 1:
            import time

            while not release.is_set():
                time.sleep(0.01)

    monkeypatch.setattr(persist_chat, "save_tmp_chat", fake_save)
    ctx = _FakeContext("ctx_order")

    first = asyncio.create_task(persist_chat.save_tmp_chat_async(ctx))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(persist_chat.save_tmp_chat_async(ctx))
    await asyncio.sleep(0.05)
    assert calls == ["ctx_order"], "second save must wait for the first"

    release.set()
    await asyncio.gather(first, second)
    assert calls == ["ctx_order", "ctx_order"]


@pytest.mark.asyncio
async def test_background_contexts_are_never_saved(monkeypatch):
    calls = []
    monkeypatch.setattr(persist_chat, "save_tmp_chat", lambda c: calls.append(c.id))
    ctx = _FakeContext("ctx_bg", AgentContextType.BACKGROUND)
    await persist_chat.save_tmp_chat_async(ctx)
    assert calls == []


@pytest.mark.asyncio
async def test_save_tmp_chats_async_waits_for_inflight_write(monkeypatch):
    order = []
    release = asyncio.Event()

    def fake_save(context):
        order.append(context.id)
        if context.id == "ctx_a":
            import time

            while not release.is_set():
                time.sleep(0.01)

    monkeypatch.setattr(persist_chat, "save_tmp_chat", fake_save)
    ctx_a, ctx_b = _FakeContext("ctx_a"), _FakeContext("ctx_b")
    monkeypatch.setattr(
        persist_chat.AgentContext, "all", classmethod(lambda cls: [ctx_a, ctx_b])
    )

    inflight = asyncio.create_task(persist_chat.save_tmp_chat_async(ctx_a))
    await asyncio.sleep(0.05)
    bulk = asyncio.create_task(persist_chat.save_tmp_chats_async())
    await asyncio.sleep(0.05)
    assert order == ["ctx_a"], "bulk save must not overtake the in-flight write"

    release.set()
    await asyncio.gather(inflight, bulk)
    assert order == ["ctx_a", "ctx_a", "ctx_b"]


def test_remove_chat_drops_the_context_lock(monkeypatch):
    ctx = _FakeContext("ctx_remove")
    persist_chat._save_lock(ctx.id)
    assert ctx.id in persist_chat._SAVE_LOCKS
    monkeypatch.setattr(persist_chat, "_delete_provider_responses_for_chat", lambda _id: None)
    monkeypatch.setattr(persist_chat, "get_chat_folder_path", lambda _id: "/nonexistent-path")
    monkeypatch.setattr(persist_chat.files, "delete_dir", lambda _p: None)
    monkeypatch.setattr(persist_chat, "remove_chat_index_entry", lambda _id: None)
    persist_chat.remove_chat(ctx.id)
    assert ctx.id not in persist_chat._SAVE_LOCKS

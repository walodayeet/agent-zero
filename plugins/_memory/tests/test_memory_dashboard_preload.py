"""Dashboard-first memory init must still import configured knowledge.

Regression for the Memory dashboard opening before a chat turn: the dashboard
calls `Memory.get_by_subdir(preload_knowledge=False)`, which used to publish a
store in `Memory.index` without importing knowledge. The next ordinary
`Memory.get` then took the cache-hit branch and never imported it, so recall
missed configured knowledge until a reload/restart.

The test drives the real dashboard handler (`MemoryDashboard._search_memories`)
and the real `Memory` code. Only storage paths and the embedding model are
fixtures, in a pytest tmp_path.
"""
import asyncio
import hashlib
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import plugins._memory.helpers.memory as memory
from helpers import extension
from plugins._memory.helpers.native_store import NativeStore
from plugins._memory.api.memory_dashboard import MemoryDashboard

FACT = "The launch code is ORANGE-FORTY-TWO."


class FakeEmbedding:
    dimension = 8

    def __init__(self):
        self.calls = 0
        self.block = False
        self.block_text = ""
        self.entered = threading.Event()
        self.release = threading.Event()

    def _vec(self, text):
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        raw = [b / 255.0 for b in digest[: self.dimension]]
        norm = sum(v * v for v in raw) ** 0.5 or 1.0
        return [v / norm for v in raw]

    def embed_documents(self, texts):
        if not texts:
            return []
        self.calls += 1
        if self.block or (self.block_text and any(self.block_text in text for text in texts)):
            self.entered.set()
            assert self.release.wait(10), "embedding barrier timeout"
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)

    async def aembed_query(self, text):
        return self._vec(text)


class _LogItem:
    def update(self, **_kwargs):
        pass

    def stream(self, **_kwargs):
        pass


class _Context:
    log = SimpleNamespace(log=lambda **_kwargs: _LogItem())

    def get_data(self, _key):
        return None


def _agent():
    return SimpleNamespace(
        config=SimpleNamespace(profile="test", knowledge_subdirs=["probe"]),
        context=_Context(),
    )


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    memory.reload()
    embedding = FakeEmbedding()
    cache_dir = tmp_path / "embcache"
    real_get_abs_path = memory.files.get_abs_path

    def get_abs_path(*parts):
        if parts and parts[0] == "tmp/memory/embeddings":
            return str(cache_dir)
        return real_get_abs_path(*parts)

    monkeypatch.setattr(memory.files, "get_abs_path", get_abs_path)
    monkeypatch.setattr(memory, "abs_db_dir", lambda sub: str(tmp_path / "memory" / sub))
    monkeypatch.setattr(
        memory,
        "abs_knowledge_dir",
        lambda kn, *subs: str(tmp_path / "knowledge" / kn / Path(*subs) if subs else tmp_path / "knowledge" / kn),
    )
    monkeypatch.setattr(memory, "get_agent_memory_subdir", lambda _agent: "default")
    monkeypatch.setattr(memory.models, "get_embedding_model", lambda *_a, **_k: embedding)
    monkeypatch.setattr(
        memory.Memory,
        "_get_embedding_config",
        staticmethod(
            lambda agent=None: SimpleNamespace(
                provider="fixture", name="probe", build_kwargs=lambda: {}
            )
        ),
    )
    knowledge = tmp_path / "knowledge" / "probe"
    knowledge.mkdir(parents=True)
    (knowledge / "fact.txt").write_text(FACT + "\n", encoding="utf-8")
    yield embedding
    memory.reload()


def _dashboard():
    return MemoryDashboard(None, None)


async def _search_default(handler, query=""):
    return await handler._search_memories(
        {
            "memory_subdir": "default",
            "area": "",
            "search": query,
            "limit": 50,
            "threshold": 0.0,
        }
    )


async def _hits(wrap):
    docs = await wrap.search_similarity_threshold(FACT, limit=5, threshold=0.0)
    return sum(1 for doc in docs if FACT in doc.page_content)


@pytest.mark.asyncio
async def test_dashboard_search_before_first_turn_imports_knowledge(isolated):
    first = await _search_default(_dashboard())
    assert first["success"] is True
    assert first["total_db_count"] == 0

    wrap = await memory.Memory.get(_agent())
    assert await _hits(wrap) == 1
    assert len(wrap.db.get_all_docs()) == 1


@pytest.mark.asyncio
async def test_control_turn_first_then_dashboard_sees_knowledge(isolated):
    wrap = await memory.Memory.get(_agent())
    assert await _hits(wrap) == 1

    response = await _search_default(_dashboard())
    assert response["success"] is True
    assert any(FACT in item["content_full"] for item in response["memories"])


@pytest.mark.asyncio
async def test_second_turn_does_not_reimport_knowledge(isolated):
    await memory.Memory.get(_agent())
    isolated.calls = 0
    wrap = await memory.Memory.get(_agent())
    assert isolated.calls == 0
    assert len(wrap.db.get_all_docs()) == 1


@pytest.mark.asyncio
async def test_concurrent_turn_waits_for_pending_import(isolated):
    await _search_default(_dashboard())
    isolated.block = True
    first = asyncio.create_task(memory.Memory.get(_agent()))
    entered = await asyncio.to_thread(isolated.entered.wait, 2)
    assert entered, "the first caller never started importing"

    second = asyncio.create_task(memory.Memory.get(_agent()))
    await asyncio.sleep(0.05)
    pending_while_importing = not second.done()

    isolated.release.set()
    await asyncio.gather(first, second)
    assert pending_while_importing
    assert await _hits(second.result()) == 1


@pytest.mark.asyncio
async def test_cross_event_loop_waiters_share_one_import(isolated):
    await _search_default(_dashboard())
    isolated.block = True
    box = {}

    def leader():
        box["leader"] = asyncio.run(memory.Memory.get(_agent()))

    def follower():
        box["follower"] = asyncio.run(memory.Memory.get(_agent()))

    leader_thread = threading.Thread(target=leader, daemon=True)
    leader_thread.start()
    assert await asyncio.to_thread(isolated.entered.wait, 5)

    follower_thread = threading.Thread(target=follower, daemon=True)
    follower_thread.start()
    await asyncio.sleep(0.2)
    follower_waited = follower_thread.is_alive()

    isolated.release.set()
    await asyncio.to_thread(leader_thread.join, 10)
    await asyncio.to_thread(follower_thread.join, 10)
    assert follower_waited
    assert await _hits(box["follower"]) == 1
    assert box["leader"].db is box["follower"].db


@pytest.mark.asyncio
async def test_cancelled_leader_does_not_cancel_follower_import(isolated):
    await _search_default(_dashboard())
    isolated.block = True
    leader = asyncio.create_task(memory.Memory.get(_agent()))
    assert await asyncio.to_thread(isolated.entered.wait, 5)
    follower = asyncio.create_task(memory.Memory.get(_agent()))
    await asyncio.sleep(0.05)

    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    isolated.release.set()

    wrap = await follower
    assert await _hits(wrap) == 1


@pytest.mark.asyncio
async def test_reload_mid_import_keeps_newest_knowledge(isolated, tmp_path):
    old = "Reload race marker is OLD."
    new = "Reload race marker is NEW."
    knowledge = tmp_path / "knowledge" / "probe" / "fact.txt"
    knowledge.write_text(old + "\n", encoding="utf-8")
    isolated.block_text = old

    first = asyncio.create_task(memory.Memory.get(_agent()))
    assert await asyncio.to_thread(isolated.entered.wait, 5)
    knowledge.write_text(new + "\n", encoding="utf-8")
    reload_task = asyncio.create_task(memory.Memory.reload(_agent()))
    await asyncio.sleep(0.2)
    assert not reload_task.done()

    isolated.release.set()
    await first
    await reload_task
    wrap = await memory.Memory.get(_agent())
    old_docs = await wrap.search_similarity_threshold(old, limit=5, threshold=0.0)
    new_docs = await wrap.search_similarity_threshold(new, limit=5, threshold=0.0)
    assert len(wrap.db.get_all_docs()) == 1
    assert sum(1 for doc in old_docs if old in doc.page_content) == 0
    assert sum(1 for doc in new_docs if new in doc.page_content) == 1


@pytest.mark.asyncio
async def test_cancelled_reload_leaves_store_and_import_intact(isolated, tmp_path):
    old = "Cancelled reload marker is OLD."
    new = "Cancelled reload marker is NEW."
    knowledge = tmp_path / "knowledge" / "probe" / "fact.txt"
    knowledge.write_text(old + "\n", encoding="utf-8")
    isolated.block_text = old

    first = asyncio.create_task(memory.Memory.get(_agent()))
    assert await asyncio.to_thread(isolated.entered.wait, 5)
    store_before = memory.Memory.index["default"]

    reload_task = asyncio.create_task(memory.Memory.reload(_agent()))
    await asyncio.sleep(0.05)
    assert not reload_task.done()
    reload_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reload_task

    assert memory.Memory.index["default"] is store_before
    isolated.release.set()
    wrap = await first
    old_after_cancel = await wrap.search_similarity_threshold(old, limit=5, threshold=0.0)
    assert sum(1 for doc in old_after_cancel if old in doc.page_content) == 1

    knowledge.write_text(new + "\n", encoding="utf-8")
    await memory.Memory.reload(_agent())
    refreshed = await memory.Memory.get(_agent())
    old_docs = await refreshed.search_similarity_threshold(old, limit=5, threshold=0.0)
    new_docs = await refreshed.search_similarity_threshold(new, limit=5, threshold=0.0)
    assert len(refreshed.db.get_all_docs()) == 1
    assert sum(1 for doc in old_docs if old in doc.page_content) == 0
    assert sum(1 for doc in new_docs if new in doc.page_content) == 1


@pytest.mark.asyncio
async def test_get_during_reload_does_not_keep_a_retired_store(isolated, tmp_path):
    old = "Retired store marker is OLD."
    new = "Retired store marker is NEW."
    knowledge = tmp_path / "knowledge" / "probe" / "fact.txt"
    knowledge.write_text(old + "\n", encoding="utf-8")
    isolated.block_text = old

    first = asyncio.create_task(memory.Memory.get(_agent()))
    assert await asyncio.to_thread(isolated.entered.wait, 5)
    reload_task = asyncio.create_task(memory.Memory.reload(_agent()))
    await asyncio.sleep(0.05)
    during_reload = asyncio.create_task(memory.Memory.get(_agent()))
    await asyncio.sleep(0.05)
    assert not during_reload.done()  # joins the pending claim, does not no-op
    isolated.release.set()
    await first
    await reload_task
    during_wrap = await during_reload
    assert during_wrap.db is memory.Memory.index["default"]
    knowledge.write_text(new + "\n", encoding="utf-8")
    await memory.Memory.reload(_agent())
    refreshed = await memory.Memory.get(_agent())
    new_docs = await refreshed.search_similarity_threshold(new, limit=5, threshold=0.0)
    assert sum(1 for doc in new_docs if new in doc.page_content) == 1


@pytest.mark.asyncio
async def test_embedding_model_changed_hook_does_not_publish_stale_index(isolated, tmp_path):
    old = "Hook marker is OLD."
    new = "Hook marker is NEW."
    knowledge = tmp_path / "knowledge" / "probe" / "fact.txt"
    knowledge.write_text(old + "\n", encoding="utf-8")
    isolated.block_text = old

    first = asyncio.create_task(memory.Memory.get(_agent()))
    assert await asyncio.to_thread(isolated.entered.wait, 5)
    knowledge.write_text(new + "\n", encoding="utf-8")

    classes = extension._get_extension_classes("embedding_model_changed", agent=_agent())
    assert any(cls.__module__.endswith("_10_memory_reload") for cls in classes)
    await extension.call_extensions_async("embedding_model_changed", agent=_agent())

    fresh_task = asyncio.create_task(memory.Memory.get(_agent()))
    await asyncio.sleep(0.1)
    assert not fresh_task.done()
    isolated.release.set()
    await first
    fresh = await fresh_task
    assert await _hits_new(fresh, new) == 1

    final = await memory.Memory.get(_agent())
    old_docs = await final.search_similarity_threshold(old, limit=5, threshold=0.0)
    new_docs = await final.search_similarity_threshold(new, limit=5, threshold=0.0)
    assert len(final.db.get_all_docs()) == 1
    assert sum(1 for doc in old_docs if old in doc.page_content) == 0
    assert sum(1 for doc in new_docs if new in doc.page_content) == 1


async def _hits_new(wrap, fact):
    docs = await wrap.search_similarity_threshold(fact, limit=5, threshold=0.0)
    return sum(1 for doc in docs if fact in doc.page_content)


@pytest.mark.asyncio
async def test_embedding_hook_after_put_waits_for_old_then_publishes_new(isolated, tmp_path):
    old = "After-put hook marker is OLD."
    new = "After-put hook marker is NEW."
    pre = "preexisting conversation memory."
    knowledge = tmp_path / "knowledge" / "probe" / "fact.txt"
    knowledge.write_text(old + "\n", encoding="utf-8")

    seeded = await memory.Memory.get(_agent())
    await seeded.insert_text(pre)
    memory.reload()
    knowledge.write_text(old + " variant\n", encoding="utf-8")
    memory.Memory._get_embedding_config = staticmethod(
        lambda agent=None: SimpleNamespace(provider="fixture", name="old2", build_kwargs=lambda: {})
    )

    entered = threading.Event()
    release = threading.Event()
    original_put = NativeStore.put

    def blocked_put(self, docs, **kwargs):
        result = original_put(self, docs, **kwargs)
        if any(old in doc.page_content for doc in docs):
            entered.set()
            assert release.wait(10), "post-put barrier timeout"
        return result

    NativeStore.put = blocked_put
    try:
        first = asyncio.create_task(memory.Memory.get(_agent()))
        assert await asyncio.to_thread(entered.wait, 5)
        knowledge.write_text(new + "\n", encoding="utf-8")
        memory.Memory._get_embedding_config = staticmethod(
            lambda agent=None: SimpleNamespace(provider="fixture", name="new", build_kwargs=lambda: {})
        )
        await extension.call_extensions_async("embedding_model_changed", agent=_agent())
        following = asyncio.create_task(memory.Memory.get(_agent()))
        second = asyncio.create_task(memory.Memory.get(_agent()))
        direct = asyncio.create_task(
            memory.Memory.get_by_subdir("default", preload_knowledge=False)
        )
        await asyncio.sleep(0.1)
        assert not following.done()
        assert not second.done()
        assert not direct.done()
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        release.set()
        await first
        wrap = await following
        direct_wrap = await direct
        assert direct_wrap.db is not None
    finally:
        release.set()
        NativeStore.put = original_put

    final = await memory.Memory.get(_agent())
    texts = [doc.page_content for doc in final.db.get_all_docs().values()]
    old_docs = await final.search_similarity_threshold(old, limit=5, threshold=0.0)
    new_docs = await final.search_similarity_threshold(new, limit=5, threshold=0.0)
    assert len(texts) == 2  # preexisting + NEW
    assert any(pre in text for text in texts)
    assert sum(1 for doc in old_docs if old in doc.page_content) == 0
    assert sum(1 for doc in new_docs if new in doc.page_content) == 1
    assert wrap.db is final.db

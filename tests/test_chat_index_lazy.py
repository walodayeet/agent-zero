from __future__ import annotations

import json
import sys
import types
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import persist_chat


def _write_chat(path: Path, ctxid: str, name: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "id": ctxid,
                "name": name,
                "created_at": "2026-01-01T00:00:00+00:00",
                "last_message": "2026-01-02T00:00:00+00:00",
                "type": "user",
                "agent_profile": "agent0",
                "output_data": {"parent_context_id": None},
                "log": {"guid": "g", "logs": []},
                "agents": [],
            }
        ),
        encoding="utf-8",
    )


def test_index_refresh_and_cache_roundtrip(tmp_path, monkeypatch) -> None:
    index_path = tmp_path / "usr" / "index.json"
    chat_root = tmp_path / "chats"
    monkeypatch.setattr(persist_chat, "_chat_index_path", lambda: str(index_path))
    monkeypatch.setattr(
        persist_chat,
        "_get_chat_file_path",
        lambda ctxid: str(chat_root / ctxid / persist_chat.CHAT_FILE_NAME),
    )
    monkeypatch.setattr(persist_chat, "_INDEX_META_CACHE", None)
    monkeypatch.setattr(persist_chat, "CHATS_FOLDER", str(chat_root))

    _write_chat(chat_root / "abc" / persist_chat.CHAT_FILE_NAME, "abc", "Alpha")

    index = persist_chat.refresh_chat_index()
    assert list(index["entries"]) == ["abc"]
    rows = persist_chat.indexed_chat_outputs()
    assert rows[0]["id"] == "abc"
    assert rows[0]["name"] == "Alpha"

    persist_chat.remove_chat_index_entry("abc")
    assert persist_chat.indexed_chat_outputs() == []
    (chat_root / "abc" / persist_chat.CHAT_FILE_NAME).unlink()
    assert persist_chat.refresh_chat_index()["entries"] == {}


def test_index_meta_tolerates_partial_context() -> None:
    context = types.SimpleNamespace(id="ctx", name="Name")
    meta = persist_chat._chat_meta_from_context(context)
    assert meta["id"] == "ctx"
    assert meta["name"] == "Name"
    assert meta["no"] == 0
    assert meta["type"] == "user"


def _fixture(monkeypatch, tmp_path):
    index_path = tmp_path / "usr" / "index.json"
    chat_root = tmp_path / "chats"
    monkeypatch.setattr(persist_chat, "_chat_index_path", lambda: str(index_path))
    monkeypatch.setattr(
        persist_chat,
        "_get_chat_file_path",
        lambda ctxid: str(chat_root / ctxid / persist_chat.CHAT_FILE_NAME),
    )
    monkeypatch.setattr(persist_chat, "_INDEX_META_CACHE", None)
    monkeypatch.setattr(persist_chat, "CHATS_FOLDER", str(chat_root))
    return index_path, chat_root


def test_unnamed_chat_does_not_render_its_uuid(tmp_path, monkeypatch) -> None:
    """A chat with no name must not surface its context id as the sidebar label.

    The id is a UUID; rendering it verbatim is what the sidebar used to show.
    An empty name lets chats-store.displayName() fall back to "Chat #N".
    """
    index_path, chat_root = _fixture(monkeypatch, tmp_path)
    ctxid = "E7E4FAB2-3AB1-4170-A9CC-508A8F0B8179"
    _write_chat(chat_root / ctxid / persist_chat.CHAT_FILE_NAME, ctxid, "")

    index = persist_chat.refresh_chat_index()
    assert index["entries"][ctxid]["meta"]["name"] == ""

    rows = persist_chat.indexed_chat_outputs()
    assert rows[0]["name"] != ctxid


def test_named_chat_keeps_its_name(tmp_path, monkeypatch) -> None:
    index_path, chat_root = _fixture(monkeypatch, tmp_path)
    _write_chat(chat_root / "abc" / persist_chat.CHAT_FILE_NAME, "abc", "VGU DORM")

    rows = persist_chat.refresh_chat_index(), persist_chat.indexed_chat_outputs()
    assert rows[1][0]["name"] == "VGU DORM"


def test_stale_uuid_name_in_the_index_is_repaired(tmp_path, monkeypatch) -> None:
    """Entries written by older builds cached the id as the name.

    refresh_chat_index() must re-derive those rows even though chat.json did not
    change, otherwise the stale UUID survives every restart.
    """
    index_path, chat_root = _fixture(monkeypatch, tmp_path)
    ctxid = "E7E4FAB2-3AB1-4170-A9CC-508A8F0B8179"
    chat_file = chat_root / ctxid / persist_chat.CHAT_FILE_NAME
    _write_chat(chat_file, ctxid, "")
    stat = chat_file.stat()

    # Simulate the old cached row: correct signature, name == ctxid.
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": {
                    ctxid: {
                        "signature": [stat.st_mtime_ns, stat.st_size],
                        "meta": {"id": ctxid, "name": ctxid, "no": 0},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    index = persist_chat.refresh_chat_index()
    assert index["entries"][ctxid]["meta"]["name"] == ""

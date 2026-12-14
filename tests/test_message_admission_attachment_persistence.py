"""Persisted attachment-content fingerprints across real chat reload/restart.

The same message id + text + attachment name is a retry; if the attachment bytes
changed, the send must be rejected with the 409 attachment conflict instead of
being reported as a duplicate. The in-memory keyed digest cannot survive a
process restart, so the committed row stores a per-message salted HMAC of an
unkeyed attachment-content digest:

* only `salt` + `fingerprint` are persisted (no paths, text hashes, or raw
  content hashes), and they are **disk-only**: `export_json_chat` and the HTTP
  export handler strip them, while the on-disk chat file keeps them for restart
  and disk transfer;
* legacy rows without the field keep the previous name/text duplicate behaviour
  instead of failing;
* the admission boundary is a fake `communicate_human`; these tests prove
  admission/persistence semantics, not model-turn execution.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import textwrap
import threading
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from werkzeug.datastructures import FileStorage, MultiDict

from agent import AgentConfig, AgentContext
from api.message_async import MessageAsync
from helpers import extension, persist_chat

REPO_ROOT = Path(__file__).resolve().parents[1]
MESSAGE_ID = "att-persist"


class _Task:
    """Minimal admitted task; no model turn is started."""


class AttachmentHarness:
    def __init__(self, monkeypatch, tmp_path):
        self.attempts = 0
        self.upload_dir = tmp_path / "uploads"
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        import api.message as message_module

        def _upload_path(*parts):
            if len(parts) == 1:
                return str(self.upload_dir)
            return os.path.join(*[str(part) for part in parts])

        monkeypatch.setattr(
            message_module,
            "files",
            SimpleNamespace(get_abs_path=_upload_path),
        )
        async def no_extensions(*args, **kwargs):
            return None

        monkeypatch.setattr(extension, "call_extensions_async", no_extensions)
        self.ctx = self._create()

    def _create(self):
        ctx = AgentContext(config=AgentConfig(mcp_servers="", profile="agent0"), set_current=False)
        AgentContext._contexts[ctx.id] = ctx
        ctx.communicate_human = self._admit
        return ctx

    def _admit(self, message):
        self.attempts += 1
        return _Task()

    def uploads_are(self, body: bytes) -> bool:
        return (self.upload_dir / "input.txt").read_bytes() == body

    def reload(self):
        persist_chat.save_tmp_chat(self.ctx)
        ctxid = self.ctx.id
        AgentContext.remove(ctxid)
        self.ctx = persist_chat.load_chat(ctxid)
        assert self.ctx is not None, "cold reload failed"
        self.ctx.communicate_human = self._admit

    def close(self):
        AgentContext.remove(self.ctx.id)


@pytest.fixture
def harness(monkeypatch, tmp_path, isolated_chat_storage):
    state = AttachmentHarness(monkeypatch, tmp_path)
    try:
        yield state
    finally:
        state.close()


def _request(context, files, *, message_id=MESSAGE_ID, text="same"):
    return SimpleNamespace(
        content_type="multipart/form-data",
        form={"text": text, "context": context.id, "message_id": message_id},
        files=MultiDict(
            [("attachments", FileStorage(BytesIO(body), filename=name)) for name, body in files]
        ),
    )


async def _send(context, files, **kwargs):
    return await MessageAsync(None, threading.RLock()).process(
        {}, _request(context, files, **kwargs)
    )


def _status(result):
    return getattr(result, "status_code", None)


def _unverified(result):
    return (
        isinstance(result, dict)
        and result.get("attachment_verification_unavailable") is True
    )


def _user_rows(context):
    return [row for row in context.log.logs if row.type == "user"]


@pytest.mark.asyncio
async def test_inflight_identical_multipart_retry_waits_and_duplicates(
    harness, monkeypatch
):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def pause(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()

    monkeypatch.setattr(extension, "call_extensions_async", pause)
    first = asyncio.create_task(_send(harness.ctx, [("input.txt", b"AAAA")]))
    await asyncio.wait_for(entered.wait(), 3)
    second = asyncio.create_task(_send(harness.ctx, [("input.txt", b"AAAA")]))
    await asyncio.sleep(0.05)
    assert not second.done(), "an identical in-flight retry must wait for the leader"
    release.set()
    first_result = await asyncio.wait_for(first, 3)
    second_result = await asyncio.wait_for(second, 3)
    assert first_result["message"] == "Message received."
    assert second_result["message"] == "Duplicate message ignored."
    assert not _unverified(second_result)
    assert harness.attempts == 1
    assert len(_user_rows(harness.ctx)) == 1


@pytest.mark.asyncio
async def test_inflight_changed_multipart_retry_waits_then_conflicts(
    harness, monkeypatch
):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def pause(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()

    monkeypatch.setattr(extension, "call_extensions_async", pause)
    first = asyncio.create_task(_send(harness.ctx, [("input.txt", b"AAAA")]))
    await asyncio.wait_for(entered.wait(), 3)
    second = asyncio.create_task(_send(harness.ctx, [("input.txt", b"BBBB")]))
    await asyncio.sleep(0.05)
    assert not second.done(), "a changed in-flight retry must wait for the leader"
    release.set()
    assert (await asyncio.wait_for(first, 3))["message"] == "Message received."
    second_result = await asyncio.wait_for(second, 3)
    assert _status(second_result) == 409
    assert second_result.get_json()["code"] == "MESSAGE_ATTACHMENT_CONFLICT"
    assert harness.uploads_are(b"AAAA")
    assert harness.attempts == 1
    assert len(_user_rows(harness.ctx)) == 1


@pytest.mark.asyncio
async def test_concurrent_legacy_duplicates_report_unverified(harness):
    await _send(harness.ctx, [("input.txt", b"AAAA")])
    serialized = persist_chat._serialize_log(harness.ctx.log)
    for row in serialized["logs"]:
        row.pop("attachment_fingerprint", None)
    harness.ctx.log = persist_chat._deserialize_log(serialized)
    harness.ctx.log.context = harness.ctx

    results = await asyncio.gather(
        _send(harness.ctx, [("input.txt", b"BBBB")]),
        _send(harness.ctx, [("input.txt", b"CCCC")]),
    )
    assert all(isinstance(result, dict) for result in results)
    assert all(
        result["message"] == "Duplicate message ignored." for result in results
    )
    assert all(_unverified(result) for result in results)
    assert harness.attempts == 1
    assert len(_user_rows(harness.ctx)) == 1


@pytest.mark.asyncio
async def test_changed_attachment_bytes_conflict_across_real_save_and_reload(harness):
    first = await _send(harness.ctx, [("input.txt", b"AAAA")])
    assert first["message"] == "Message received."
    assert harness.attempts == 1

    changed = await _send(harness.ctx, [("input.txt", b"BBBB")])
    assert _status(changed) == 409

    harness.reload()
    changed = await _send(harness.ctx, [("input.txt", b"BBBB")])
    assert _status(changed) == 409, "changed bytes after reload must not be a duplicate"

    same = await _send(harness.ctx, [("input.txt", b"AAAA")])
    assert same["message"] == "Duplicate message ignored."
    assert not _unverified(same), "a persisted fingerprint makes this duplicate verifiable"
    assert harness.attempts == 1
    assert len(_user_rows(harness.ctx)) == 1


@pytest.mark.asyncio
async def test_persisted_fingerprint_is_salted_private_and_absent_from_export(harness):
    await _send(harness.ctx, [("input.txt", b"AAAA")])
    await _send(harness.ctx, [("input.txt", b"AAAA")], message_id="att-persist-2")

    disk = persist_chat._serialize_context(harness.ctx)
    rows = {row.get("id"): row for row in disk["log"]["logs"] if row.get("type") == "user"}
    first = rows[MESSAGE_ID]["attachment_fingerprint"]
    second = rows["att-persist-2"]["attachment_fingerprint"]
    assert set(first) == {"salt", "fingerprint"}
    assert len(first["salt"]) == 32
    assert len(first["fingerprint"]) == 64
    # Per-message salt: identical bytes must not produce a linkable identifier.
    assert first["salt"] != second["salt"]
    assert first["fingerprint"] != second["fingerprint"]
    # Not a raw content hash, and no name/path/text is stored beside it.
    assert first["fingerprint"] != hashlib.sha256(b"AAAA").hexdigest()
    assert "input.txt" not in json.dumps(first)
    assert "AAAA" not in json.dumps(first)

    # Client projections never carry it.
    wire = json.dumps(
        {
            "items": harness.ctx.log.items().items,
            "rows": [row.output() for row in harness.ctx.log.logs],
            "ctx": harness.ctx.output(),
        },
        default=str,
    )
    assert "attachment_fingerprint" not in wire
    assert first["fingerprint"] not in wire
    assert first["salt"] not in wire

    # Wire-facing exports strip it; the on-disk form above keeps it.
    exported = persist_chat.export_json_chat(harness.ctx)
    assert "attachment_fingerprint" not in exported
    assert first["fingerprint"] not in exported

    from api.chat_export import ExportChat

    response = await ExportChat(None, threading.RLock()).process(
        {"ctxid": harness.ctx.id}, None
    )
    assert "attachment_fingerprint" not in response["content"]
    assert first["fingerprint"] not in response["content"]


@pytest.mark.asyncio
async def test_legacy_row_without_fingerprint_falls_back_gracefully(harness):
    await _send(harness.ctx, [("input.txt", b"AAAA")])
    serialized = persist_chat._serialize_log(harness.ctx.log)
    for row in serialized["logs"]:
        row.pop("attachment_fingerprint", None)
    harness.ctx.log = persist_chat._deserialize_log(serialized)
    harness.ctx.log.context = harness.ctx

    changed = await _send(harness.ctx, [("input.txt", b"BBBB")])
    # Without a persisted fingerprint the name/text match is the only evidence:
    # keep the 200 duplicate but mark the attachment verification unavailable.
    assert isinstance(changed, dict)
    assert changed["message"] == "Duplicate message ignored."
    assert _unverified(changed)
    assert harness.attempts == 1

    # A malformed persisted value is treated as absent, not as a crash/conflict.
    harness.ctx.log.logs[-1].attachment_fingerprint = {
        "salt": "not-hex",
        "fingerprint": "short",
    }
    changed = await _send(harness.ctx, [("input.txt", b"CCCC")])
    assert isinstance(changed, dict)
    assert changed["message"] == "Duplicate message ignored."
    assert _unverified(changed)


@pytest.mark.asyncio
async def test_corrupt_persisted_fingerprints_fall_back_without_500(harness):
    """Unicode/nonhex/truncated metadata must be treated as absent, not crash."""
    await _send(harness.ctx, [("input.txt", b"AAAA")])
    serialized = persist_chat._serialize_log(harness.ctx.log)
    valid_row = next(row for row in serialized["logs"] if row.get("id") == MESSAGE_ID)
    valid = valid_row["attachment_fingerprint"]
    corrupt = [
        {"salt": valid["salt"], "fingerprint": "\u00e9" * 64},
        {"salt": "zz" * 16, "fingerprint": valid["fingerprint"]},
        {"salt": valid["salt"][:8], "fingerprint": valid["fingerprint"]},
        {"salt": valid["salt"], "fingerprint": valid["fingerprint"][:-1]},
    ]
    for metadata in corrupt:
        row = dict(valid_row)
        row["attachment_fingerprint"] = metadata
        serialized["logs"] = [row]
        harness.ctx.log = persist_chat._deserialize_log(serialized)
        harness.ctx.log.context = harness.ctx
        changed = await _send(harness.ctx, [("input.txt", b"BBBB")])
        assert isinstance(changed, dict), metadata
        assert changed["message"] == "Duplicate message ignored.", metadata
        assert _unverified(changed), metadata
        assert harness.attempts == 1


@pytest.mark.asyncio
async def test_changed_second_attachment_conflicts_while_identical_batch_duplicates(harness):
    await _send(harness.ctx, [("a.txt", b"one"), ("b.txt", b"two")])
    harness.reload()

    same = await _send(harness.ctx, [("a.txt", b"one"), ("b.txt", b"two")])
    assert same["message"] == "Duplicate message ignored."
    assert not _unverified(same)

    changed = await _send(harness.ctx, [("a.txt", b"one"), ("b.txt", b"TWO")])
    assert _status(changed) == 409
    assert harness.attempts == 1


@pytest.mark.asyncio
async def test_text_only_retry_remains_duplicate_without_a_fingerprint(harness):
    def request(text):
        return SimpleNamespace(
            content_type="application/json",
            get_json=lambda: {"text": text, "context": harness.ctx.id, "message_id": "text-only"},
        )

    async def send(text):
        return await MessageAsync(None, threading.RLock()).process({}, request(text))

    assert (await send("hello"))["message"] == "Message received."
    assert (await send("hello"))["message"] == "Duplicate message ignored."
    disk = persist_chat._serialize_context(harness.ctx)
    rows = [row for row in disk["log"]["logs"] if row.get("id") == "text-only"]
    assert rows and "attachment_fingerprint" not in rows[0]


WRITER = textwrap.dedent(
    """
    import asyncio, json, os, sys, threading
    from io import BytesIO
    from types import SimpleNamespace
    from werkzeug.datastructures import FileStorage, MultiDict
    from agent import AgentConfig, AgentContext
    from api.message_async import MessageAsync
    from helpers import extension, persist_chat
    import api.message as message_module

    chats, uploads, export_path = sys.argv[1:4]
    os.makedirs(chats, exist_ok=True)
    os.makedirs(uploads, exist_ok=True)
    persist_chat._get_chat_file_path = lambda cid: os.path.join(chats, cid, "chat.json")
    persist_chat._chat_index_path = lambda: os.path.join(chats, ".index.json")
    persist_chat._INDEX_META_CACHE = None
    def _upload_path(*parts):
        if len(parts) == 1:
            return uploads
        return os.path.join(*[str(part) for part in parts])
    message_module.files = SimpleNamespace(get_abs_path=_upload_path)
    async def no_extensions(*args, **kwargs):
        return None
    extension.call_extensions_async = no_extensions
    class Task:
        pass
    def admit(message):
        return Task()
    ctx = AgentContext(config=AgentConfig(mcp_servers="", profile="agent0"), set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    ctx.communicate_human = admit
    request = SimpleNamespace(
        content_type="multipart/form-data",
        form={"text": "same", "context": ctx.id, "message_id": "proc-att"},
        files=MultiDict([("attachments", FileStorage(BytesIO(b"AAAA"), filename="input.txt"))]),
    )
    result = asyncio.run(MessageAsync(None, threading.RLock()).process({}, request))
    persist_chat.save_tmp_chat(ctx)
    with open(export_path, "w", encoding="utf-8") as handle:
        handle.write(persist_chat.export_json_chat(ctx))
    print("RESULT:" + json.dumps({"ctxid": ctx.id, "message": result.get("message") if isinstance(result, dict) else None}))
    """
)

READER = textwrap.dedent(
    """
    import asyncio, json, os, shutil, sys, threading
    from io import BytesIO
    from types import SimpleNamespace
    from werkzeug.datastructures import FileStorage, MultiDict
    from agent import AgentConfig, AgentContext
    from api.message_async import MessageAsync
    from helpers import extension, persist_chat
    import api.message as message_module

    chats, uploads, export_path, ctxid, chats2 = sys.argv[1:6]
    os.makedirs(uploads, exist_ok=True)
    persist_chat._chat_index_path = lambda: os.path.join(chats, ".index.json")
    persist_chat._INDEX_META_CACHE = None
    persist_chat._get_chat_file_path = lambda cid: os.path.join(chats, cid, "chat.json")
    def _upload_path(*parts):
        if len(parts) == 1:
            return uploads
        return os.path.join(*[str(part) for part in parts])
    message_module.files = SimpleNamespace(get_abs_path=_upload_path)
    async def no_extensions(*args, **kwargs):
        return None
    extension.call_extensions_async = no_extensions
    attempts = {"n": 0}
    class Task:
        pass
    def admit(message):
        attempts["n"] += 1
        return Task()
    def send(context, body):
        request = SimpleNamespace(
            content_type="multipart/form-data",
            form={"text": "same", "context": context.id, "message_id": "proc-att"},
            files=MultiDict([("attachments", FileStorage(BytesIO(body), filename="input.txt"))]),
        )
        return asyncio.run(MessageAsync(None, threading.RLock()).process({}, request))
    def status(result):
        return getattr(result, "status_code", None)

    ctx = persist_chat.load_chat(ctxid)
    assert ctx is not None, "reader could not load the saved chat"
    ctx.communicate_human = admit
    changed = send(ctx, b"BBBB")
    same = send(ctx, b"AAAA")

    # Disk transfer: copy the chat folder to a second root and load it there.
    shutil.copytree(os.path.join(chats, ctxid), os.path.join(chats2, ctxid), dirs_exist_ok=True)
    AgentContext.remove(ctxid)
    persist_chat._get_chat_file_path = lambda cid: os.path.join(chats2, cid, "chat.json")
    transferred = persist_chat.load_chat(ctxid)
    assert transferred is not None, "reader could not load the transferred chat"
    transferred.communicate_human = admit
    transferred_changed = send(transferred, b"BBBB")

    # Exported (sanitized) transfer: the private fingerprint is intentionally absent.
    imported_ids = persist_chat.load_json_chats([open(export_path, encoding="utf-8").read()])
    imported = AgentContext.get(imported_ids[0])
    imported.communicate_human = admit
    export_changed = send(imported, b"BBBB")

    print("RESULT:" + json.dumps({
        "changed_status": status(changed),
        "same_message": same.get("message") if isinstance(same, dict) else None,
        "same_unverified": bool(isinstance(same, dict) and same.get("attachment_verification_unavailable") is True),
        "transferred_status": status(transferred_changed),
        "export_changed_is_duplicate": isinstance(export_changed, dict),
        "export_changed_unverified": bool(isinstance(export_changed, dict) and export_changed.get("attachment_verification_unavailable") is True),
        "attempts": attempts["n"],
        "transferred_ctxid": transferred.id,
    }))
    """
)


def _run_script(script: Path, args: list[str], env: dict) -> dict:
    completed = subprocess.run(
        [sys.executable, str(script), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    for line in completed.stdout.splitlines():
        if line.startswith("RESULT:"):
            return json.loads(line[len("RESULT:") :])
    raise AssertionError(f"script produced no RESULT line: {completed.stdout[-2000:]}")


def test_actual_process_reload_and_disk_transfer_keep_conflict_detection(
    isolated_chat_storage, tmp_path
):
    chats = tmp_path / "process-chats"
    chats2 = tmp_path / "process-chats-transfer"
    uploads = tmp_path / "process-uploads"
    export_path = tmp_path / "export.json"
    writer = tmp_path / "writer.py"
    reader = tmp_path / "reader.py"
    writer.write_text(WRITER, encoding="utf-8")
    reader.write_text(READER, encoding="utf-8")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["A0_LCM_DISABLE_WRITES"] = "1"
    env["A0_PROMPT_CACHE"] = "0"
    env["A0_TURN_METRICS_FILE"] = str(tmp_path / "turns.jsonl")

    written = _run_script(writer, [str(chats), str(uploads), str(export_path)], env)
    assert written["message"] == "Message received."

    read = _run_script(
        reader,
        [str(chats), str(uploads), str(export_path), written["ctxid"], str(chats2)],
        env,
    )
    assert read["changed_status"] == 409, read
    assert read["same_message"] == "Duplicate message ignored.", read
    assert read["same_unverified"] is False, read
    assert read["transferred_status"] == 409, read
    # Sanitized export: no persisted fingerprint, so the legacy name/text path
    # keeps the duplicate but marks attachment verification unavailable.
    assert read["export_changed_is_duplicate"] is True, read
    assert read["export_changed_unverified"] is True, read
    assert read["attempts"] == 0, read

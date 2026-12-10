"""Regression tests for Pass 26: lazy-chat resolution, chat load tolerance, boot self-heal.

1. agent.AgentContext.resolve hydrates a saved chat without touching the current context.
2. Integration/plugin chat lookups resolve on-disk chats (whatsapp session scan stays safe).
3. persist_chat._deserialize_log / _deserialize_context tolerate junk payloads.
4. helpers.boot_watchdog arms, succeeds on an open port, and fires on a stall.
"""

import socket
import threading

import pytest
from unittest.mock import MagicMock, patch


def _async_mock():
    from unittest.mock import AsyncMock

    return AsyncMock()


# ---------------------------------------------------------------- AgentContext
def test_resolve_hydrates_without_switching_current():
    from agent import AgentContext

    hydrated = MagicMock(name="hydrated")
    with patch.object(AgentContext, "get", return_value=None), patch.object(
        AgentContext, "set_current"
    ) as set_current, patch(
        "helpers.persist_chat.load_chat", return_value=hydrated
    ) as load:
        assert AgentContext.resolve("abc") is hydrated

    load.assert_called_once_with("abc")
    set_current.assert_not_called()


def test_resolve_returns_live_context_without_loading():
    from agent import AgentContext

    live = MagicMock(name="live")
    with patch.object(AgentContext, "get", return_value=live), patch(
        "helpers.persist_chat.load_chat"
    ) as load:
        assert AgentContext.resolve("abc") is live
    load.assert_not_called()


def test_resolve_empty_id_is_none():
    from agent import AgentContext

    assert AgentContext.resolve("") is None


def test_find_chats_by_jid_survives_a_vanishing_context():
    from agent import AgentContext
    from plugins._whatsapp_integration.helpers import handler

    def _fake(chat_id: str, *, active: bool, output: dict):
        ctx = AgentContext.__new__(AgentContext)
        ctx.data = {handler.CTX_WA_CHAT_ID: chat_id, "wa_active": active}
        ctx.output = lambda: dict(output)
        return ctx

    keep = _fake("jid@x", active=True, output={"last_message": "hi"})
    gone = _fake("jid@x", active=False, output={"created_at": "2026-01-01"})

    contexts = {"a": keep, "b": gone}
    with patch.object(
        handler.AgentContext, "_contexts", contexts, create=True
    ), patch.object(handler.AgentContext, "get", return_value=None):
        assert handler._find_chats_by_jid("jid@x") == ["a", "b"]


def test_scheduler_resume_resolves_a_saved_chat():
    """Deleting a running task must reach a chat that is not loaded yet.

    AgentContext.get() only sees live contexts; with lazy chats a task whose chat
    was never opened would be left running, because delete_task() resets it
    through that lookup.
    """
    import asyncio

    from agent import AgentContext
    from plugins._scheduler.helpers import scheduler_handler as scheduler_tool

    hydrated = MagicMock(name="hydrated")
    hydrated.id = "saved-chat"
    task = MagicMock(context_id="saved-chat", state=scheduler_tool.TaskState.RUNNING, uuid="t1")
    registry = MagicMock()
    registry.get_task_by_uuid.return_value = task
    registry.update_task = _async_mock()
    registry.save = _async_mock()
    registry.run_task_by_uuid = _async_mock()
    registry.remove_task_by_uuid = _async_mock()

    tool = scheduler_tool.SchedulerTool.__new__(scheduler_tool.SchedulerTool)
    tool.agent = MagicMock()
    tool.agent.context.id = "other-chat"

    with patch.object(AgentContext, "get", return_value=None), patch.object(
        AgentContext, "resolve", return_value=hydrated
    ) as resolve, patch.object(
        scheduler_tool.TaskScheduler, "get", return_value=registry
    ):
        asyncio.run(tool.delete_task(uuid="t1"))

    resolve.assert_called_once_with("saved-chat")


def test_telegram_binding_resolves_a_saved_chat():
    """A bound Telegram chat must hydrate instead of starting a duplicate."""
    from agent import AgentContext
    from plugins._telegram_integration.helpers import handler

    hydrated = MagicMock(name="hydrated")
    hydrated.data = {
        handler.CTX_TG_BOT: "bot",
        handler.CTX_TG_USER_ID: 1,
        handler.CTX_TG_CHAT_ID: 2,
    }
    with patch.object(handler, "_load_state", return_value={"chats": {"k": "saved-chat"}}), patch.object(
        handler, "_map_key", return_value="k"
    ), patch.object(AgentContext, "get", return_value=None), patch.object(
        AgentContext, "resolve", return_value=hydrated
    ) as resolve:
        assert handler.get_bound_context("bot", 1, 2) is hydrated
    resolve.assert_called_once_with("saved-chat")


# ------------------------------------------------------------------ chat load
def test_deserialize_log_tolerates_missing_and_junk():
    import helpers.persist_chat as persist_chat

    assert persist_chat._deserialize_log(None).logs == []
    log = persist_chat._deserialize_log({"logs": ["junk", {}, {"type": "user", "kvps": "no"}]})
    assert len(log.logs) == 2
    assert log.logs[0].type == "agent"
    assert log.logs[1].type == "user"


def test_deserialize_context_tolerates_junk_payload():
    import helpers.persist_chat as persist_chat

    with patch.object(
        persist_chat, "initialize_agent", MagicMock(return_value=MagicMock(profile=""))
    ), patch.object(persist_chat, "Agent", MagicMock()):
        context = persist_chat._deserialize_context(
            {
                "id": "x",
                "type": "nonsense",
                "data": "not-a-dict",
                "output_data": ["nope"],
                "agents": [{"number": "junk"}, "bad"],
                "log": {"logs": ["junk"]},
            }
        )

    assert context.id == "x"
    assert context.type.value == "user"
    # AgentContext injects its own bookkeeping keys; the junk payload must not leak.
    assert isinstance(context.data, dict) and "not-a-dict" not in context.data
    assert context.output_data == {}


def test_load_chat_returns_none_for_unreadable_payload(tmp_path, monkeypatch):
    import helpers.persist_chat as persist_chat

    chat_file = tmp_path / "chat.json"
    chat_file.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(persist_chat, "_get_chat_file_path", lambda ctxid: str(chat_file))
    monkeypatch.setattr(persist_chat.files, "exists", lambda path: True)

    assert persist_chat.load_chat("broken-json") is None


# --------------------------------------------------------------- boot watchdog
def _open_port() -> tuple[socket.socket, int]:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    return server, server.getsockname()[1]


def test_boot_watchdog_exits_when_port_opens():
    from helpers import boot_watchdog

    server, port = _open_port()
    try:
        thread = boot_watchdog.arm(port, seconds=30, interval=0.1)
        assert thread is not None
        thread.join(5)
        assert not thread.is_alive()
    finally:
        server.close()


def test_boot_watchdog_fires_on_stall():
    from helpers import boot_watchdog

    fired = []
    thread = boot_watchdog.arm(
        1,
        seconds=0.3,
        interval=0.05,
        on_timeout=lambda host, port, elapsed: fired.append((host, port)),
    )
    thread.join(5)
    assert fired == [("127.0.0.1", 1)]


def test_boot_watchdog_disabled_with_zero_budget():
    from helpers import boot_watchdog

    assert boot_watchdog.arm(5000, seconds=0) is None


def test_boot_watchdog_reads_env_budget(monkeypatch):
    from helpers import boot_watchdog

    monkeypatch.setenv("A0_BOOT_STALL_SECONDS", "0")
    assert boot_watchdog.arm(5000) is None

    monkeypatch.setenv("A0_BOOT_STALL_SECONDS", "not-a-number")
    fired = []
    thread = boot_watchdog.arm(
        1, interval=0.05, on_timeout=lambda *a: fired.append(True)
    )
    assert isinstance(thread, threading.Thread)
    assert thread.daemon
    # Default budget (180s) must not fire immediately.
    thread.join(0.3)
    assert not fired


# ------------------------------------------------- chat deletion / save seam
def test_save_tmp_chat_skips_unregistered_context():
    from types import SimpleNamespace

    from agent import AgentContextType
    import helpers.persist_chat as persist_chat

    context = SimpleNamespace(id="gone", type=AgentContextType.USER)
    with patch.object(persist_chat.AgentContext, "get", return_value=None), patch.object(
        persist_chat, "_write_atomic"
    ) as write:
        persist_chat.save_tmp_chat(context)

    write.assert_not_called()


def test_save_tmp_chat_writes_registered_context():
    from types import SimpleNamespace

    from agent import AgentContextType
    import helpers.persist_chat as persist_chat

    context = SimpleNamespace(id="live", type=AgentContextType.USER)
    with patch.object(
        persist_chat.AgentContext, "get", return_value=context
    ), patch.object(persist_chat, "_write_atomic") as write, patch.object(
        persist_chat, "_serialize_context", lambda ctx: {"id": ctx.id}
    ), patch.object(
        persist_chat, "update_chat_index"
    ), patch.object(
        persist_chat, "mark_chat_saved"
    ):
        persist_chat.save_tmp_chat(context)

    write.assert_called_once()


def test_turn_journal_does_not_recreate_a_deleted_chat_folder(tmp_path, monkeypatch):
    """Deleting a chat mid-turn must not leave a phantom folder behind."""
    from helpers import turn_journal

    missing = tmp_path / "usr" / "chats" / "deleted-chat" / "turn-journal.jsonl"
    monkeypatch.setattr(turn_journal, "_path", lambda ctxid: missing)

    turn_journal.append("deleted-chat", "turn_start")

    assert not missing.parent.exists()
    assert not missing.exists()


def test_turn_journal_appends_when_folder_exists(tmp_path, monkeypatch):
    from helpers import turn_journal

    target = tmp_path / "chat" / "turn-journal.jsonl"
    target.parent.mkdir(parents=True)
    monkeypatch.setattr(turn_journal, "_path", lambda ctxid: target)

    turn_journal.append("chat", "turn_start")

    assert "turn_start" in target.read_text(encoding="utf-8")


def test_stranded_rows_heal_when_the_turn_never_ended(monkeypatch, tmp_path):
    """A `finished: false` row heals based on the journal, not its position.

    The common shape is a daemon killed mid-turn, which leaves the stranded row as
    the LAST item -- so a `[:-1]` slice misses it entirely and the answer pane hangs
    on a live stream forever. `turn_journal.incomplete(ctxid)` is the authority.
    """
    from helpers import persist_chat, turn_journal

    payload = {
        "guid": "g",
        "logs": [
            {"type": "response", "content": "dead stream", "kvps": {"finished": False}},
            {"type": "code_exe", "content": "later step"},
            {"type": "response", "content": "killed mid-turn", "kvps": {"finished": False}},
        ],
    }

    # Turn never ended -> every stranded row must be closed, including the last.
    def flags(log):
        return [it.kvps.get("finished") if isinstance(it.kvps, dict) else "n/a" for it in log.logs]

    # Turn never ended -> every stranded row must be closed, including the last.
    monkeypatch.setattr(turn_journal, "incomplete", lambda ctxid: True)
    assert flags(persist_chat._deserialize_log(payload, "ctxA")) == [True, "n/a", True]

    # Journal says the turn completed -> the mid-transcript row is still a corpse
    # (rule 1: it has successors), and nothing trailing stays streamable either.
    monkeypatch.setattr(turn_journal, "incomplete", lambda ctxid: False)
    assert flags(persist_chat._deserialize_log(payload, "ctxB")) == [True, "n/a", False]


def test_stranded_row_heals_without_a_context_id():
    """No id means no journal to consult, so fail closed (never leave a phantom)."""
    from helpers import persist_chat

    log = persist_chat._deserialize_log(
        {"guid": "g", "logs": [{"type": "response", "content": "x", "kvps": {"finished": False}}]}
    )
    assert log.logs[0].kvps.get("finished") is True


def test_serialize_marks_a_blanked_stream_finished():
    """The same invariant must hold on write, not only on read."""
    from helpers import persist_chat
    from helpers.log import Log

    log = Log()
    log.log("response", "dead stream", kvps={"finished": False})
    log.log("code_exe", "later step")

    saved = persist_chat._serialize_log(log)
    assert saved["logs"][0]["kvps"]["finished"] is True

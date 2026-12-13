from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import turn_journal


def test_turn_journal_resume_detection(tmp_path, monkeypatch):
    path = tmp_path / "journal.jsonl"
    monkeypatch.setattr(turn_journal, "_path", lambda _ctxid: path)

    turn_journal.append("ctx", "turn_start")
    turn_journal.append("ctx", "tool_start", tool="terminal")
    assert turn_journal.incomplete("ctx") is True

    turn_journal.append("ctx", "turn_end", status="ok")
    assert turn_journal.incomplete("ctx") is False
    assert turn_journal.last_event("ctx")["event"] == "turn_end"


def test_turn_journal_compaction_keeps_recent_turns(tmp_path, monkeypatch):
    path = tmp_path / "journal.jsonl"
    monkeypatch.setattr(turn_journal, "_path", lambda _ctxid: path)
    for i in range(5):
        turn_journal.append("ctx", "turn_start")
        turn_journal.append("ctx", "turn_end", status=str(i))
    turn_journal.compact("ctx", keep=2)
    lines = path.read_text().splitlines()
    assert len(lines) == 4
    assert '"status":"4"' in lines[-1]


def test_load_chat_reports_incomplete_journal(tmp_path, monkeypatch):
    from helpers import persist_chat, settings, extension
    from agent import AgentContext
    from initialize import initialize_agent

    journal = tmp_path / "turn-journal.jsonl"
    monkeypatch.setattr(turn_journal, "_path", lambda _ctxid: journal)
    chat_file = tmp_path / "chat.json"
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *args, **kwargs: None)
    monkeypatch.setattr(persist_chat, "_get_chat_file_path", lambda _ctxid: str(chat_file))
    monkeypatch.setattr(persist_chat, "update_chat_index", lambda _ctx: None)
    original = AgentContext(config=initialize_agent(), id="ctx")
    persist_chat.save_tmp_chat(original)
    AgentContext.remove("ctx")
    real_get_settings = settings.get_settings
    monkeypatch.setattr(
        settings,
        "get_settings",
        lambda: {**real_get_settings(), "turn_journal_resume": "report"},
    )
    turn_journal.append("ctx", "turn_start")
    turn_journal.append("ctx", "tool_start", tool="terminal")

    context = persist_chat.load_chat("ctx")

    assert context is not None and AgentContext.get("ctx") is context
    assert context.data["turn_journal_incomplete"] is True
    assert turn_journal.last_event("ctx")["event"] == "turn_resumed"
    AgentContext.remove("ctx")

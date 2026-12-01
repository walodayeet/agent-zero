import json
import os

import pytest

from helpers import files
from api import ui_debug_log as module
from api.ui_debug_log import UiDebugLog


class _Request:
    pass


def _handler() -> UiDebugLog:
    return UiDebugLog.__new__(UiDebugLog)


@pytest.mark.asyncio
async def test_ui_debug_log_is_disabled_without_the_env_flag(monkeypatch, tmp_path):
    monkeypatch.delenv("A0_UI_DEBUG_LOG", raising=False)
    monkeypatch.setattr(module.files, "get_abs_path", lambda *parts: str(tmp_path.joinpath(*parts)))

    result = await _handler().process({"events": [{"action": "toggle"}]}, _Request())

    assert result == {"ok": False, "disabled": True}
    assert not tmp_path.joinpath("usr", "logs", "ui-debug.log").exists()


@pytest.mark.asyncio
async def test_ui_debug_log_appends_one_json_line_per_event(monkeypatch, tmp_path):
    monkeypatch.setenv("A0_UI_DEBUG_LOG", "true")
    monkeypatch.setattr(module.files, "get_abs_path", lambda *parts: str(tmp_path.joinpath(*parts)))
    log_path = tmp_path / "usr" / "logs" / "ui-debug.log"

    events = [
        {"ts": 1, "source": "chats-store", "action": "init", "detail": "{}", "expanded": 0, "count": 3},
        {"ts": 2, "source": "chats-store", "action": "toggle", "id": "abc", "expanded": 1, "count": 3},
    ]
    first = await _handler().process({"events": events}, _Request())
    second = await _handler().process({"events": [events[1]]}, _Request())

    assert first == {"ok": True, "written": 2}
    assert second == {"ok": True, "written": 1}
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    records = [json.loads(line) for line in lines]
    assert [record["action"] for record in records] == ["init", "toggle", "toggle"]
    assert records[1]["id"] == "abc"
    assert records[1]["client_ts"] == 2
    # Unknown keys are dropped rather than serialized blindly.
    assert all(set(record) <= {"ts", "client_ts", "source", "action", "id", "detail", "expanded", "count"} for record in records)


@pytest.mark.asyncio
async def test_ui_debug_log_rotates_when_the_file_grows(monkeypatch, tmp_path):
    monkeypatch.setenv("A0_UI_DEBUG_LOG", "1")
    monkeypatch.setattr(module.files, "get_abs_path", lambda *parts: str(tmp_path.joinpath(*parts)))
    monkeypatch.setattr(module, "MAX_BYTES", 16)
    log_path = tmp_path / "usr" / "logs" / "ui-debug.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("x" * 64, encoding="utf-8")

    await _handler().process({"events": [{"action": "init"}]}, _Request())

    assert log_path.with_suffix(".log.1").exists()
    assert len(log_path.read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.asyncio
async def test_ui_debug_log_rejects_a_non_list_payload(monkeypatch):
    monkeypatch.setenv("A0_UI_DEBUG_LOG", "1")
    result = await _handler().process({"events": {"action": "toggle"}}, _Request())
    assert result["ok"] is False
    assert "list" in result["error"]

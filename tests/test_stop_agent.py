import threading
from pathlib import Path

import pytest
from flask import Response

from agent import AgentContext
from api.stop import Stop


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class _Log:
    def __init__(self) -> None:
        self.progress_calls = []
        self.entries = []

    def set_progress(self, progress: str, *, active: bool) -> None:
        self.progress_calls.append((progress, active))

    def log(self, **kwargs) -> None:
        self.entries.append(kwargs)


class _Context:
    id = "chat-1"

    def __init__(self) -> None:
        self.paused = True
        self.killed = False
        self.log = _Log()

    def is_running(self) -> bool:
        return True

    def kill_process(self) -> None:
        self.killed = True


@pytest.mark.asyncio
async def test_stop_endpoint_cancels_without_replacing_the_run(monkeypatch) -> None:
    context = _Context()
    handler = Stop(app=None, thread_lock=threading.RLock())  # type: ignore[arg-type]

    def use_context(ctxid: str):
        assert ctxid == context.id
        return context

    monkeypatch.setattr(AgentContext, "use", use_context)

    result = await handler.process(
        {"context": context.id}, request=None  # type: ignore[arg-type]
    )

    assert context.killed is True
    assert context.paused is False
    assert context.log.progress_calls == [("", False)]
    assert context.log.entries == [
        {
            "type": "info",
            "content": "Agent process stopped.",
            "finished": True,
        }
    ], "a log double without a user row keeps the legacy visible marker"
    assert result == {
        "message": "Agent process stopped.",
        "context": context.id,
        "stopped": True,
    }


@pytest.mark.asyncio
async def test_stop_endpoint_requires_an_explicit_context() -> None:
    handler = Stop(app=None, thread_lock=threading.RLock())  # type: ignore[arg-type]

    result = await handler.process({}, request=None)  # type: ignore[arg-type]

    assert isinstance(result, Response)
    assert result.status_code == 400
    assert Stop.requires_auth() is True
    assert Stop.requires_csrf() is True


def test_composer_stop_button_preserves_queue_keyboard_behavior() -> None:
    input_store = (
        PROJECT_ROOT / "webui/components/chat/input/input-store.js"
    ).read_text(encoding="utf-8")
    chat_bar = (
        PROJECT_ROOT / "webui/components/chat/input/chat-bar-input.html"
    ).read_text(encoding="utf-8")

    assert 'if (running && !hasInput) return "stop";' in input_store
    assert 'if (state === "stop") return "Stop agent";' in input_store
    assert 'await globalThis.sendJsonData("/stop", { context });' in input_store
    assert '$store.chatInput.activateSendButton()' in chat_bar
    assert ':aria-label="$store.chatInput.sendButtonTitle"' in chat_bar
    assert "#send-button.stop" in chat_bar

    # Enter keeps using sendMessage(), whose empty-input path sends the queue.
    assert "$event.preventDefault();\n        this.sendMessage();" in input_store
    assert 'return "Press Enter to send queued messages";' in input_store


def _stop_harness(monkeypatch, *, running=True, turn_state="active", on_kill=None):
    from helpers.log import Log
    from helpers import persist_chat, task_runtime

    log = Log()
    log.log(type="user", content="hello", id="user-1")
    log.log(type="agent", content="working", id="step-1")
    saves = []

    monkeypatch.setattr(task_runtime, "clear_pending_wakes", lambda context: None)
    monkeypatch.setattr(task_runtime, "suppress_wakes", lambda context: None)
    monkeypatch.setattr(task_runtime, "cancel_context_tasks_sync", lambda *args, **kwargs: None)
    monkeypatch.setattr(persist_chat, "save_tmp_chat", lambda context: saves.append(context))

    class Context:
        id = "stop-harness"

        def __init__(self) -> None:
            self.paused = True
            self.log = log
            self._turn_state = turn_state

        def is_running(self) -> bool:
            return running

        def kill_process(self) -> None:
            if on_kill is not None:
                on_kill(log)

    return Context(), log, saves


def test_stop_marks_the_owning_user_row_and_persists_once(monkeypatch) -> None:
    from api.stop import stop_context
    from helpers import state_snapshot

    context, log, saves = _stop_harness(monkeypatch)
    result = stop_context(context)

    assert result["stopped"] is True
    marker = log.logs[0].kvps["turn_stopped_at"]
    assert isinstance(marker, float) and marker > 0
    assert len(log.logs) == 2, "no legacy terminal row is appended"
    assert not any(
        item.type == "info" and item.content == "Agent process stopped."
        for item in log.logs
    )
    assert len(saves) == 1, "the durable marker is persisted exactly once"
    summary = state_snapshot._summarize_turn(
        list(log.logs), 0, turn_active=False, is_last_turn=True, version=1
    )
    assert summary["state"] == "stopped"
    assert marker <= summary["end"] < marker + 1, "terminal end is the stop instant"


def test_idle_stop_does_not_fabricate_a_turn_or_write(monkeypatch) -> None:
    from api.stop import stop_context

    context, log, saves = _stop_harness(monkeypatch, running=False, turn_state="ended")
    before = len(log.logs)
    result = stop_context(context)

    assert result["stopped"] is False
    assert len(log.logs) == before, "an idle Stop appends no terminal row"
    assert "turn_stopped_at" not in (log.logs[0].kvps or {})
    assert saves == []


def test_stop_raced_new_user_marks_the_old_turn_without_appending_after_it(monkeypatch) -> None:
    from api.stop import stop_context
    from helpers import state_snapshot

    def accept_new_user(log):
        log.log(type="user", content="next turn", id="user-2")

    context, log, saves = _stop_harness(monkeypatch, on_kill=accept_new_user)
    result = stop_context(context)

    assert result["stopped"] is True
    assert log.logs[0].kvps["turn_stopped_at"] > 0
    assert len(log.logs) == 3, "no stop row is appended into the new user's turn"
    assert log.logs[-1].type == "user" and log.logs[-1].id == "user-2"
    assert not any(
        item.type == "info" and item.content == "Agent process stopped."
        for item in log.logs
    )
    assert len(saves) == 1
    summary = state_snapshot._summarize_turn(
        list(log.logs), 0, turn_active=False, is_last_turn=False, version=1
    )
    assert summary["state"] == "stopped"

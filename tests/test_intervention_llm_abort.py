import asyncio
import threading
from types import SimpleNamespace

import pytest

from agent import AgentConfig, AgentContext, UserMessage
from api.nudge import Nudge
from helpers import extension, tokens


@pytest.mark.asyncio
async def test_nudge_cancels_active_turn_and_materializes_system_message(monkeypatch):
    monkeypatch.setattr(tokens, "approximate_tokens", len)
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *args, **kwargs: None)

    async def no_extensions(*args, **kwargs):
        pass

    monkeypatch.setattr(extension, "call_extensions_async", no_extensions)
    context = AgentContext(config=AgentConfig(mcp_servers=""), id="nudge-context", paused=True)
    started = threading.Event()
    cancelled = threading.Event()

    async def active_turn():
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def monologue():
        return context.agent0.history.output()[-1]["content"]

    monkeypatch.setattr(context.agent0, "monologue", monologue)
    try:
        context.run_task(active_turn)
        assert started.wait(5)
        assert context.is_running()

        response = await Nudge(None, threading.RLock()).process({"ctxid": context.id}, None)

        assert response["ctxid"] == context.id
        assert cancelled.wait(5)
        assert not context.paused
        assert await context.task.result(timeout=5) == {
            "system_message": [context.agent0.read_prompt("fw.msg_nudge.md")],
        }
    finally:
        AgentContext.remove(context.id)


def test_user_message_during_run_sets_intervention():
    context = AgentContext.__new__(AgentContext)

    current = SimpleNamespace(intervention=None, data={})

    context.task = SimpleNamespace(is_alive=lambda: True)
    context.paused = True
    context.streaming_agent = current
    context.agent0 = current

    message = UserMessage("intervene")
    context.communicate(message)

    assert current.intervention is message
    assert context.paused is False

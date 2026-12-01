"""Retried sends must not duplicate the user row or start a second turn."""

import threading
from types import SimpleNamespace

import pytest

from agent import AgentContext
from api.message import Message
from initialize import initialize_agent


@pytest.mark.asyncio
async def test_duplicate_message_id_is_ignored():
    ctx = AgentContext(config=initialize_agent(), id="dup-message", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        ctx.log.log(type="user", heading="", content="original", kvps={}, id="dup-1")
        request = SimpleNamespace(
            content_type="application/json",
            get_json=lambda: {"text": "Say AGAIN", "context": ctx.id, "message_id": "dup-1"},
        )

        task, returned = await Message(None, threading.RLock()).communicate({}, request)

        assert task is None, "a retried message must not start a second turn"
        assert returned is ctx
        users = [i for i in ctx.log.logs if i.type == "user"]
        assert len(users) == 1, "the retry must not add a second user row"
    finally:
        AgentContext.remove(ctx.id)

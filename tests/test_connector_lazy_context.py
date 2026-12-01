"""Connector endpoints must hydrate saved chats, not 404 on lazy ones."""

from unittest.mock import patch

from agent import AgentContext
from initialize import initialize_agent
from plugins._a0_connector.helpers.chat_context import resolve_context


def test_resolve_context_hydrates_a_saved_chat(isolated_chat_storage):
    saved = AgentContext(config=initialize_agent(), id="lazy-saved", set_current=False)
    AgentContext._contexts[saved.id] = saved
    try:
        from helpers import persist_chat

        persist_chat.save_tmp_chat(saved)
    finally:
        AgentContext._contexts.pop(saved.id, None)

    loaded = resolve_context("lazy-saved")
    try:
        assert loaded is not None, "saved chat was not hydrated"
        assert loaded.id == "lazy-saved"
    finally:
        AgentContext.remove("lazy-saved")


def test_resolve_context_returns_none_for_unknown(tmp_path):
    assert resolve_context("no-such-chat") is None


def test_ws_association_hydrates_a_saved_chat(isolated_chat_storage):
    """A mobile client subscribing to a saved chat must get subscribed, not ""."""
    from plugins._a0_connector.api.ws_connector import WsConnector
    from plugins._a0_connector.helpers.ws_runtime import subscribed_contexts_for_sid

    saved = AgentContext(config=initialize_agent(), id="lazy-ws", set_current=False)
    AgentContext._contexts[saved.id] = saved
    try:
        from helpers import persist_chat

        persist_chat.save_tmp_chat(saved)
    finally:
        AgentContext._contexts.pop(saved.id, None)

    try:
        sid = "test-sid-1"
        associated = WsConnector._associate_declared_context(
            None, {"context_id": "lazy-ws"}, sid
        )
        assert associated == "lazy-ws"
        assert "lazy-ws" in subscribed_contexts_for_sid(sid)
    finally:
        from plugins._a0_connector.helpers.ws_runtime import unsubscribe_sid_from_context

        unsubscribe_sid_from_context("test-sid-1", "lazy-ws")
        AgentContext.remove("lazy-ws")


def test_extract_context_id_aliases():
    """All aliases (context_id, context, ctxid) must resolve cleanly."""
    from plugins._a0_connector.helpers.chat_context import extract_context_id

    assert extract_context_id({"context_id": "c1"}) == "c1"
    assert extract_context_id({"context": "c2"}) == "c2"
    assert extract_context_id({"ctxid": "c3"}) == "c3"
    assert extract_context_id({"other": "c4"}) == ""
    assert extract_context_id(None) == ""

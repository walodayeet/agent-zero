from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from helpers.ws_manager import WsResult
from plugins._a0_connector.api import ws_connector as ws_module
from plugins._a0_connector.api.ws_connector import (
    WsConnector,
    _attachment_log_metadata,
)
from plugins._a0_connector.helpers.event_bridge import log_entry_to_connector_event


def test_attachment_log_metadata_keeps_only_safe_basenames() -> None:
    assert _attachment_log_metadata(
        [
            "/a0/usr/uploads/scan.png",
            r"C:\\Users\\person\\result.jpg",
            "https://agent.test/api/image_get?path=/a0/usr/uploads/chart.webp&token=secret#view",
            "/a0/usr/uploads/",
            "",
        ]
    ) == {
        "attachments": ["scan.png", "result.jpg", "image_get"]
    }


def test_attachment_log_metadata_omits_empty_metadata() -> None:
    assert _attachment_log_metadata([]) == {}
    assert _attachment_log_metadata(["", "/"]) == {}


def test_attachment_log_metadata_decodes_encoded_separators() -> None:
    assert _attachment_log_metadata(
        [
            "https://host/%2Fhome%2Falice%2Fsecret.png",
            "https://host/C:%5CUsers%5CAlice%5Csecret.png",
        ]
    ) == {"attachments": ["secret.png", "secret.png"]}


def test_attachment_log_metadata_strips_encoded_query_and_fragment_suffixes() -> None:
    assert _attachment_log_metadata(
        [
            "https://host/report%3Ftoken%3Dsecret.png",
            "https://host/image%23private-fragment.png",
        ]
    ) == {"attachments": ["report", "image"]}


def test_attachment_log_metadata_decodes_double_encoded_separators() -> None:
    assert _attachment_log_metadata(
        [
            "https://host/%252Fhome%252Fuser%252Fsecret.png",
            "https://host/C:%255CUsers%255CAlice%255Csecret.png",
        ]
    ) == {"attachments": ["secret.png", "secret.png"]}


def test_attachment_log_metadata_strips_double_encoded_delimiter_suffixes() -> None:
    assert _attachment_log_metadata(
        [
            "https://host/report%253Ftoken%253Dredacted.png",
            "https://host/image%2523private-fragment.png",
        ]
    ) == {"attachments": ["report", "image"]}


def test_attachment_log_metadata_omits_paths_exceeding_decode_limit() -> None:
    assert _attachment_log_metadata(
        ["https://host/%25252Fhome%25252Fuser%25252Fsecret.png"]
    ) == {}


class RecordingLog:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.guid = "attachment-fixture"
        self.logs: list[SimpleNamespace] = []
        self.calls: list[dict[str, object]] = []

    def log(self, **kwargs: object) -> SimpleNamespace:
        assert kwargs.pop("expected_guid", self.guid) == self.guid
        pending = kwargs.pop("admission_pending", False)
        self.calls.append(dict(kwargs))
        row = SimpleNamespace(log=self, _admission_pending=pending, **kwargs)
        self.logs.append(row)
        return row


@pytest.mark.asyncio
async def test_websocket_admission_failure_reports_error_once(monkeypatch):
    from agent import AgentContext
    from initialize import initialize_agent

    context = AgentContext(config=initialize_agent(), id="ws-admission-failure", set_current=False)
    handler = WsConnector(None, None)
    monkeypatch.setattr(handler, "_resolve_context", AsyncMock(return_value=(context, context.id)))
    monkeypatch.setattr(ws_module, "subscribed_contexts_for_sid", lambda _sid: {context.id})
    monkeypatch.setattr(context, "communicate_human", lambda _msg: (_ for _ in ()).throw(RuntimeError("admission failed")))
    handler._emit_context_error = AsyncMock()
    handler._emit_context_complete = AsyncMock()
    try:
        result = await handler._handle_send_message(
            {"context_id": context.id, "message": "hello", "client_message_id": "failed"}, "sid"
        )
        rendered = result.as_result(handler_id="connector", fallback_correlation_id=None)
        assert rendered["ok"] is False and rendered["error"]["code"] == "AGENT_ERROR"
        handler._emit_context_error.assert_awaited_once_with(
            context_id=context.id, code="AGENT_ERROR", message="admission failed"
        )
        handler._emit_context_complete.assert_awaited_once_with(
            context_id=context.id, payload={"status": "error", "error": "admission failed"}
        )
    finally:
        AgentContext.remove(context.id)


@pytest.mark.asyncio
async def test_websocket_admission_copies_context_and_is_idempotent(monkeypatch):
    import threading
    from agent import AgentContext
    from initialize import initialize_agent

    context = AgentContext(config=initialize_agent(), id="ws-context-target", set_current=False)
    previous = AgentContext(config=initialize_agent(), id="ws-context-previous", set_current=False)
    AgentContext.set_current(previous.id)
    entered, release = threading.Event(), threading.Event()
    seen = []
    async def runner(agent, message, token):
        seen.append(AgentContext.current().id)
        entered.set()
        await asyncio.to_thread(release.wait)
        return "ok"
    context._process_human_chain = runner
    handler = WsConnector(None, None)
    monkeypatch.setattr(handler, "_resolve_context", AsyncMock(return_value=(context, context.id)))
    monkeypatch.setattr(ws_module, "subscribed_contexts_for_sid", lambda _sid: {context.id})
    handler._emit_context_complete = AsyncMock()
    handler._emit_context_error = AsyncMock()
    try:
        payload = {"context_id": context.id, "message": "hello", "client_message_id": "same-id"}
        first = await handler._handle_send_message(payload, "sid")
        assert await asyncio.to_thread(entered.wait, 5)
        duplicate = await handler._handle_send_message(payload, "sid")
        assert first["status"] == "accepted" and duplicate["duplicate"] is True
        assert seen == [context.id] and AgentContext.current() is previous
        assert len([row for row in context.log.logs if row.id == "same-id"]) == 1
        release.set()
        assert await asyncio.wait_for(context.task.result(), 5) == "ok"
    finally:
        release.set()
        AgentContext.remove(context.id)
        AgentContext.remove(previous.id)


@pytest.mark.asyncio
async def test_websocket_attachment_names_reach_replayed_user_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = RecordingLog()
    context = SimpleNamespace(id="ctx-1", log=log, communicate_human=lambda message: SimpleNamespace())
    monkeypatch.setattr("agent.AgentContext.use", lambda _id: context)
    from agent import AgentContext
    monkeypatch.setitem(AgentContext._contexts, context.id, context)
    handler = WsConnector(None, None)
    monkeypatch.setattr(
        handler,
        "_resolve_context",
        AsyncMock(return_value=(context, "ctx-1")),
    )
    monkeypatch.setattr(
        ws_module,
        "subscribed_contexts_for_sid",
        lambda sid: {"ctx-1"} if sid == "sid-cli" else set(),
    )

    scheduled: list[bool] = []

    def close_scheduled(coroutine: object) -> SimpleNamespace:
        close = getattr(coroutine, "close")
        close()
        scheduled.append(True)
        return SimpleNamespace()

    monkeypatch.setattr(asyncio, "create_task", close_scheduled)

    result = await handler._handle_send_message(
        {
            "context_id": "ctx-1",
            "message": "Review these",
            "attachments": [
                "/a0/usr/uploads/scan.png",
                "/a0/usr/uploads/result.jpg",
            ],
            "client_message_id": "client-1",
        },
        "sid-cli",
    )

    assert result == {
        "context_id": "ctx-1",
        "status": "accepted",
        "client_message_id": "client-1",
    }
    assert scheduled == [True]
    assert log.calls == [
        {
            "type": "user",
            "heading": "",
            "content": "Review these",
            "kvps": {"attachments": ["scan.png", "result.jpg"]},
            "id": "client-1",
        }
    ]

    replayed = log_entry_to_connector_event(
        {"no": 0, **log.calls[0]},
        "ctx-1",
    )
    assert replayed["event"] == "user_message"
    assert replayed["data"]["meta"] == {
        "attachments": ["scan.png", "result.jpg"]
    }


@pytest.mark.asyncio
async def test_websocket_text_only_message_keeps_empty_kvps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = RecordingLog()
    context = SimpleNamespace(id="ctx-1", log=log, communicate_human=lambda message: SimpleNamespace())
    monkeypatch.setattr("agent.AgentContext.use", lambda _id: context)
    from agent import AgentContext
    monkeypatch.setitem(AgentContext._contexts, context.id, context)
    handler = WsConnector(None, None)
    monkeypatch.setattr(
        handler,
        "_resolve_context",
        AsyncMock(return_value=(context, "ctx-1")),
    )
    monkeypatch.setattr(
        ws_module,
        "subscribed_contexts_for_sid",
        lambda sid: {"ctx-1"} if sid == "sid-cli" else set(),
    )

    def close_scheduled(coroutine: object) -> SimpleNamespace:
        getattr(coroutine, "close")()
        return SimpleNamespace()

    monkeypatch.setattr(asyncio, "create_task", close_scheduled)
    await handler._handle_send_message(
        {"context_id": "ctx-1", "message": "Text only"},
        "sid-cli",
    )
    assert log.calls[0]["kvps"] == {}


@pytest.mark.asyncio
async def test_websocket_malformed_attachment_url_keeps_message_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = RecordingLog()
    context = SimpleNamespace(id="ctx-1", log=log, communicate_human=lambda message: SimpleNamespace())
    monkeypatch.setattr("agent.AgentContext.use", lambda _id: context)
    from agent import AgentContext
    monkeypatch.setitem(AgentContext._contexts, context.id, context)
    handler = WsConnector(None, None)
    monkeypatch.setattr(
        handler,
        "_resolve_context",
        AsyncMock(return_value=(context, "ctx-1")),
    )
    monkeypatch.setattr(
        ws_module,
        "subscribed_contexts_for_sid",
        lambda sid: {"ctx-1"} if sid == "sid-cli" else set(),
    )

    scheduled: list[bool] = []

    def close_scheduled(coroutine: object) -> SimpleNamespace:
        getattr(coroutine, "close")()
        scheduled.append(True)
        return SimpleNamespace()

    monkeypatch.setattr(asyncio, "create_task", close_scheduled)

    result = await handler._handle_send_message(
        {
            "context_id": "ctx-1",
            "message": "Review this",
            "attachments": ["http://["],
            "client_message_id": "client-malformed",
        },
        "sid-cli",
    )

    assert result == {
        "context_id": "ctx-1",
        "status": "accepted",
        "client_message_id": "client-malformed",
    }
    assert scheduled == [True]
    assert log.calls[0]["kvps"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (
            {
                "message": "image",
                "attachments": [{"path": "data:image/png;base64,AAAA"}],
            },
            "INVALID_ATTACHMENTS",
        ),
        ({"message": "", "attachments": []}, "MISSING_MESSAGE"),
    ],
)
async def test_websocket_rejected_attachments_do_not_reach_context(
    payload: dict[str, object],
    code: str,
) -> None:
    handler = WsConnector(None, None)
    result = await handler.process("connector_send_message", payload, "sid-cli")
    assert isinstance(result, WsResult)
    rendered = result.as_result(handler_id="test", fallback_correlation_id=None)
    assert rendered["ok"] is False
    assert rendered["error"]["code"] == code

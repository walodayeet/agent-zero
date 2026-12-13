"""Retried sends must not duplicate the user row or start a second turn."""

import asyncio
import threading
from types import SimpleNamespace

import pytest
from werkzeug.datastructures import FileStorage, MultiDict

from agent import AgentConfig, AgentContext, UserMessage
from api.api_message import ApiMessage
from api.message import Message
from api.message_async import MessageAsync
from api.message_queue_send import MessageQueueSend
from helpers import extension, message_queue as mq
from initialize import initialize_agent
from plugins._a0_connector.api import ws_connector
from plugins._a0_connector.api.v1.message_send import MessageSend


@pytest.mark.asyncio
async def test_duplicate_message_id_is_ignored():
    ctx = AgentContext(config=initialize_agent(), id="dup-message", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        ctx.log.log(type="user", heading="", content="original", kvps={}, id="dup-1")
        # A retry re-sends the SAME id AND the SAME text (the client retries the
        # request it already made). Matching on id alone dropped real messages
        # whose id happened to collide with any existing row.
        request = SimpleNamespace(
            content_type="application/json",
            get_json=lambda: {"text": "original", "context": ctx.id, "message_id": "dup-1"},
        )

        task, returned = await Message(None, threading.RLock()).communicate({}, request)

        assert task is None, "a retried message must not start a second turn"
        assert returned is ctx
        users = [i for i in ctx.log.logs if i.type == "user"]
        assert len(users) == 1, "the retry must not add a second user row"
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
async def test_reused_message_id_with_different_text_is_not_dropped(monkeypatch):
    """An id collision must not silently discard the user's text.

    The dedupe compared ids across every row type, so a new message whose id
    matched an old row was answered with 200 "Duplicate message ignored." while
    its text vanished.
    """
    async def no_extensions(*args, **kwargs):
        pass
    monkeypatch.setattr("helpers.extension.call_extensions_async", no_extensions)
    ctx = AgentContext(config=initialize_agent(), id="dup-message-2", set_current=False)
    ctx.communicate_human = lambda message: object()
    AgentContext._contexts[ctx.id] = ctx
    try:
        ctx.log.log(type="user", heading="", content="original", kvps={}, id="dup-1")
        request = SimpleNamespace(
            content_type="application/json",
            get_json=lambda: {
                "text": "a genuinely new question",
                "context": ctx.id,
                "message_id": "dup-1",
            },
        )

        task, returned = await Message(None, threading.RLock()).communicate({}, request)

        assert task is not None, "a different message must still be dispatched"
    finally:
        AgentContext.remove(ctx.id)


@pytest.fixture
def retry_chat(monkeypatch):
    ctx = AgentContext(config=AgentConfig(mcp_servers="", profile="agent0"), set_current=False)

    async def model_boundary():
        return "synthetic answer"

    monkeypatch.setattr(ctx.agent0, "monologue", model_boundary)
    try:
        yield ctx
    finally:
        ctx.kill_process()
        AgentContext.remove(ctx.id)


def user_rows(ctx):
    return [row for row in ctx.log.logs if row.type == "user" and not (row.kvps or {}).get("admission_failed")]


def send_message(ctx, endpoint, *, text="original", message_id="retry-1"):
    lock = threading.RLock()
    if endpoint == "web":
        return MessageAsync(None, lock).process(
            {"context": ctx.id, "text": text, "message_id": message_id}, None
        )
    if endpoint == "ws":
        return ws_connector.WsConnector(None, lock)._handle_send_message(
            {"context_id": ctx.id, "message": text, "client_message_id": message_id}, "retry-sid"
        )
    handler = ApiMessage if endpoint == "api" else MessageSend
    return handler(None, lock).process(
        {"context_id": ctx.id, "message": text, "message_id": message_id}, None
    )


@pytest.fixture
def retry_extensions(monkeypatch, retry_chat):
    def install(point, *, sync=None, async_=None):
        class Sync(extension.Extension):
            def execute(self, **kwargs):
                sync(**kwargs)

        class Async(extension.Extension):
            async def execute(self, **kwargs):
                await async_(**kwargs)

        def fixture_lookup(name, **kwargs):
            if name == point:
                return [Sync if sync else Async]
            return []

        monkeypatch.setattr(extension, "_get_extension_classes", fixture_lookup)

    monkeypatch.setattr(extension, "_get_extension_classes", lambda *args, **kwargs: [])
    monkeypatch.setattr(extension, "_subprocess_plugins_for_point", lambda *args, **kwargs: [])
    monkeypatch.setattr(ws_connector, "subscribed_contexts_for_sid", lambda _: {retry_chat.id})

    async def no_socket(*args, **kwargs):
        pass

    monkeypatch.setattr(ws_connector.WsConnector, "emit_to", no_socket)
    return install


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_endpoint", ["web", "api", "v1", "ws"])
async def test_duplicate_cannot_overtake_original_before_user_row(retry_chat, retry_extensions, retry_endpoint):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def before_log(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()

    retry_extensions("user_message_ui", async_=before_log)
    first = asyncio.create_task(send_message(retry_chat, "web"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert not user_rows(retry_chat)
        duplicate = await asyncio.wait_for(send_message(retry_chat, retry_endpoint), 3)
        overtaken = len(user_rows(retry_chat))
    finally:
        release.set()
        original = await asyncio.wait_for(first, 3)
    assert original["message"] == "Message received."
    assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    assert overtaken == 0, f"{retry_endpoint} logged a second send before the original was admitted: {duplicate!r}"
    assert len(user_rows(retry_chat)) == 1
    assert [m.id for m in retry_chat.agent0.history.all_messages() if m.id == "retry-1"] == ["retry-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["web", "api", "v1", "ws"])
async def test_admission_failure_allows_same_message_retry(retry_chat, retry_extensions, endpoint):
    attempts = 0

    def fail_before_first_admission(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("fixture admission rejected")

    retry_extensions("_functions/agent/AgentContext/communicate/start", sync=fail_before_first_admission)
    if endpoint == "web":
        with pytest.raises(RuntimeError, match="fixture admission rejected"):
            await send_message(retry_chat, endpoint)
    else:
        failure = await send_message(retry_chat, endpoint)
        if endpoint == "ws":
            assert failure.as_result(handler_id="connector", fallback_correlation_id=None)["error"]["code"] == "AGENT_ERROR"
        else:
            assert failure.status_code == 500
    result = await send_message(retry_chat, endpoint)
    assert attempts == 2, f"retry never reached admission: {result!r}"
    assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    assert len(user_rows(retry_chat)) == 1


@pytest.mark.asyncio
async def test_post_admission_hook_error_does_not_redispatch(retry_chat, retry_extensions):
    def error_after_admission(**kwargs):
        raise RuntimeError("fixture end hook failed")

    retry_extensions("_functions/agent/AgentContext/communicate/end", sync=error_after_admission)
    with pytest.raises(RuntimeError, match="fixture end hook failed"):
        await send_message(retry_chat, "web")
    assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    duplicate = await send_message(retry_chat, "web")
    assert duplicate["message"] == "Duplicate message ignored."
    assert len(user_rows(retry_chat)) == 1


@pytest.mark.asyncio
async def test_cancelled_pre_admission_releases_retry_reservation(retry_chat, retry_extensions):
    entered = asyncio.Event()

    async def wait_once(**kwargs):
        if not entered.is_set():
            entered.set()
            await asyncio.Event().wait()

    retry_extensions("user_message_ui", async_=wait_once)
    first = asyncio.create_task(send_message(retry_chat, "web"))
    await asyncio.wait_for(entered.wait(), 3)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert (await send_message(retry_chat, "web"))["message"] == "Message received."
    assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    assert len(user_rows(retry_chat)) == 1


@pytest.mark.asyncio
async def test_reset_allows_new_send_without_resuming_the_old_one(retry_chat, retry_extensions):
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause_once(**kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()

    retry_extensions("user_message_ui", async_=pause_once)
    first = asyncio.create_task(send_message(retry_chat, "web"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        retry_chat.reset()

        async def model_boundary():
            return "synthetic answer"

        retry_chat.agent0.monologue = model_boundary
        assert (await send_message(retry_chat, "web"))["message"] == "Message received."
    finally:
        release.set()
        with pytest.raises(RuntimeError, match="Chat changed before message admission"):
            await asyncio.wait_for(first, 3)
    assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    assert len(user_rows(retry_chat)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_message", [False, True])
async def test_reset_during_communicate_start_hook_does_not_admit_stale_send(
    retry_chat, retry_extensions, replace_message,
):
    entered, release = threading.Event(), threading.Event()

    def pause_once(data, **kwargs):
        if replace_message:
            ctx, msg = data["args"]
            data["args"] = (ctx, UserMessage(msg.message, id=msg.id, attachments=msg.attachments))
        if not entered.is_set():
            entered.set()
            assert release.wait(5)

    retry_extensions("_functions/agent/AgentContext/communicate/start", sync=pause_once)
    first = asyncio.create_task(asyncio.to_thread(lambda: asyncio.run(send_message(retry_chat, "web"))))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert len(user_rows(retry_chat)) == 1
        retry_chat.reset()

        async def model_boundary():
            return "synthetic answer"

        retry_chat.agent0.monologue = model_boundary
    finally:
        release.set()
    with pytest.raises(RuntimeError, match="Chat changed before message admission"):
        await asyncio.wait_for(first, 5)
    assert retry_chat.task is None
    assert (await send_message(retry_chat, "web"))["message"] == "Message received."
    assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    assert len(user_rows(retry_chat)) == 1


@pytest.mark.asyncio
async def test_attachment_only_retry_does_not_overwrite_original_upload(retry_chat, retry_extensions, monkeypatch, tmp_path):
    from io import BytesIO
    from helpers import files

    original_path = files.get_abs_path

    def private_upload_path(*parts):
        if parts == ("usr/uploads",):
            return str(tmp_path / "uploads")
        return original_path(*parts)

    monkeypatch.setattr(files, "get_abs_path", private_upload_path)
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause(**kwargs):
        entered.set()
        await release.wait()

    retry_extensions("user_message_ui", async_=pause)
    handler = MessageAsync(None, threading.RLock())

    def request(body):
        return SimpleNamespace(
            content_type="multipart/form-data",
            form={"text": "", "context": retry_chat.id, "message_id": "retry-1"},
            files=MultiDict([("attachments", FileStorage(BytesIO(body), filename="input.txt"))]),
        )

    first = asyncio.create_task(handler.process({}, request(b"original bytes")))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        duplicate = await asyncio.wait_for(handler.process({}, request(b"retry bytes")), 3)
    finally:
        release.set()
        assert (await asyncio.wait_for(first, 3))["message"] == "Message received."
    assert duplicate["message"] == "Duplicate message ignored."
    assert (tmp_path / "uploads" / "input.txt").read_bytes() == b"original bytes"
    assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    assert [row.kvps["attachments"] for row in user_rows(retry_chat)] == [["input.txt"]]


@pytest.mark.asyncio
async def test_ws_and_web_upload_paths_share_retry_identity(retry_chat, retry_extensions):
    from io import BytesIO

    handler = ws_connector.WsConnector(None, threading.RLock())
    payload = {
        "context_id": retry_chat.id, "message": "same", "client_message_id": "cross-attachment",
        "attachments": ["/a0/usr/uploads/input.txt"],
    }
    assert (await handler._handle_send_message(payload, "retry-sid"))["status"] == "accepted"
    assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    request = SimpleNamespace(
        content_type="multipart/form-data",
        form={"text": "same", "context": retry_chat.id, "message_id": "cross-attachment"},
        files=MultiDict([("attachments", FileStorage(BytesIO(b"content"), filename="input.txt"))]),
    )
    duplicate = await MessageAsync(None, threading.RLock()).process({}, request)
    assert duplicate["message"] == "Duplicate message ignored."
    assert len(user_rows(retry_chat)) == 1


@pytest.mark.asyncio
async def test_same_id_is_isolated_between_chats(retry_chat, retry_extensions):
    other = AgentContext(config=retry_chat.config, set_current=False)
    other.agent0.monologue = retry_chat.agent0.monologue
    try:
        for context in (retry_chat, other):
            assert (await send_message(context, "web"))["message"] == "Message received."
            assert await context.task.result(timeout=3) == "synthetic answer"
        assert [len(user_rows(context)) for context in (retry_chat, other)] == [1, 1]
    finally:
        other.kill_process()
        AgentContext.remove(other.id)


@pytest.mark.asyncio
async def test_rewritten_message_retry_matches_original_request(retry_chat, retry_extensions):
    async def rewrite(data, **kwargs):
        data["message"] = "rewritten by plugin"

    retry_extensions("user_message_ui", async_=rewrite)
    assert (await send_message(retry_chat, "web"))["message"] == "Message received."
    assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    assert (await send_message(retry_chat, "web"))["message"] == "Duplicate message ignored."
    assert [row.content for row in user_rows(retry_chat)] == ["rewritten by plugin"]


@pytest.mark.asyncio
async def test_ws_attachment_only_retries_match_refs_not_just_basenames(retry_chat, retry_extensions):
    handler = ws_connector.WsConnector(None, threading.RLock())
    first, distinct = "/a0/usr/uploads/input.txt", "/a0/work/input.txt"
    for ref, duplicate in ((first, False), (first, True), (distinct, False)):
        result = await handler._handle_send_message(
            {"context_id": retry_chat.id, "attachments": [ref], "client_message_id": "ws-att"}, "retry-sid"
        )
        assert result["status"] == "accepted"
        assert result.get("duplicate", False) is duplicate
        assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    assert len(user_rows(retry_chat)) == 2


async def send_queued(ctx, endpoint, send_all=False):
    lock = threading.RLock()
    if endpoint == "ws":
        return await ws_connector.WsConnector(None, lock)._handle_message_queue_send(
            {"context_id": ctx.id, "send_all": send_all}, "retry-sid",
        )
    return await MessageQueueSend(None, lock).process({"context": ctx.id, "send_all": send_all}, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint,send_all", [("web", False), ("web", True), ("ws", False), ("ws", True)])
@pytest.mark.parametrize("replace", [False, True])
async def test_queued_send_cannot_admit_into_reset_or_replaced_chat(
    retry_chat, retry_extensions, monkeypatch, endpoint, send_all, replace,
):
    mq.add(retry_chat, "stale", item_id="stale")
    entered, release = threading.Event(), threading.Event()
    original_log = mq.log_user_message

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original_log(*args, **kwargs)

    monkeypatch.setattr(mq, "log_user_message", pause)
    pending = asyncio.create_task(asyncio.to_thread(
        lambda: asyncio.run(send_queued(retry_chat, endpoint, send_all)),
    ))
    current = retry_chat
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        if replace:
            current = AgentContext(config=retry_chat.config, id=retry_chat.id, set_current=False)
        else:
            retry_chat.reset()
        mq.add(current, "fresh", item_id="fresh")
    finally:
        release.set()
    with pytest.raises(RuntimeError, match="Chat changed before message admission"):
        await asyncio.wait_for(pending, 5)
    assert retry_chat.task is None and current.task is None
    assert [item["id"] for item in mq.get_queue(current)] == ["fresh"]
    assert not any(row.id == "stale" and not (row.kvps or {}).get("admission_failed") for row in user_rows(current))


@pytest.mark.asyncio
@pytest.mark.parametrize("send_all", [False, True])
async def test_stale_queue_send_does_not_pop_a_fresh_item(retry_chat, retry_extensions, monkeypatch, send_all):
    from helpers.message_admission import MessageAdmission

    mq.add(retry_chat, "old", item_id="old")
    checked, release = threading.Event(), threading.Event()
    check_current = MessageAdmission.check_current

    def pause_after_check(admission):
        check_current(admission)
        if not checked.is_set():
            checked.set()
            assert release.wait(5)

    monkeypatch.setattr(MessageAdmission, "check_current", pause_after_check)
    pending = asyncio.create_task(asyncio.to_thread(
        lambda: asyncio.run(send_queued(retry_chat, "web", send_all)),
    ))
    try:
        assert await asyncio.to_thread(checked.wait, 5)
        retry_chat.reset()
        mq.add(retry_chat, "fresh", item_id="fresh")
    finally:
        release.set()
    with pytest.raises(RuntimeError, match="Chat changed before message admission"):
        await asyncio.wait_for(pending, 5)
    assert [item["id"] for item in mq.get_queue(retry_chat)] == ["fresh"]


@pytest.mark.asyncio
@pytest.mark.parametrize("send_all", [False, True])
async def test_failed_queue_dispatch_does_not_reinsert_after_clear_before_log_reset(
    retry_chat, retry_extensions, monkeypatch, send_all,
):
    mq.add(retry_chat, "stale", item_id="stale")
    old_guid = retry_chat.log.guid
    dispatch_entered, dispatch_release = threading.Event(), threading.Event()
    clear_entered, clear_release = threading.Event(), threading.Event()
    original_clear = mq.clear

    def pause_after_clear(context):
        original_clear(context)
        clear_entered.set()
        assert clear_release.wait(5)

    def fail_before_admission(**kwargs):
        dispatch_entered.set()
        assert dispatch_release.wait(5)
        raise RuntimeError("fixture queue dispatch failed")

    monkeypatch.setattr(mq, "clear", pause_after_clear)
    retry_extensions("_functions/agent/AgentContext/communicate/start", sync=fail_before_admission)
    pending = asyncio.create_task(asyncio.to_thread(
        lambda: asyncio.run(send_queued(retry_chat, "web", send_all)),
    ))
    reset = None
    try:
        assert await asyncio.to_thread(dispatch_entered.wait, 5)
        reset = asyncio.create_task(asyncio.to_thread(retry_chat.reset))
        assert await asyncio.to_thread(clear_entered.wait, 5)
        assert retry_chat.log.guid == old_guid, "the barrier must precede log.reset"
        dispatch_release.set()
        with pytest.raises(RuntimeError, match="fixture queue dispatch failed"):
            await asyncio.wait_for(pending, 5)
        assert not mq.get_queue(retry_chat)
    finally:
        dispatch_release.set()
        clear_release.set()
        if reset is not None:
            await asyncio.wait_for(reset, 5)
    assert not mq.get_queue(retry_chat)


@pytest.mark.asyncio
@pytest.mark.parametrize("send_all", [False, True])
async def test_queue_rollback_only_before_admission(retry_chat, retry_extensions, send_all):
    mq.add(retry_chat, "first", item_id="first")
    mq.add(retry_chat, "second", item_id="second")

    def fail(**kwargs):
        raise RuntimeError("fixture queue dispatch failed")

    retry_extensions("_functions/agent/AgentContext/communicate/start", sync=fail)
    with pytest.raises(RuntimeError, match="fixture queue dispatch failed"):
        await send_queued(retry_chat, "web", send_all)
    assert [item["id"] for item in mq.get_queue(retry_chat)] == ["first", "second"]
    retry_extensions("_functions/agent/AgentContext/communicate/end", sync=fail)
    with pytest.raises(RuntimeError, match="fixture queue dispatch failed"):
        await send_queued(retry_chat, "web", send_all)
    assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    assert [item["id"] for item in mq.get_queue(retry_chat)] == ([] if send_all else ["second"])


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["web", "api", "v1", "ws"])
async def test_same_id_with_distinct_text_and_no_id_dispatch(retry_chat, retry_extensions, endpoint):
    for text in ("original", "different"):
        await send_message(retry_chat, endpoint, text=text)
        assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    for _ in range(2):
        await send_message(retry_chat, endpoint, text="anonymous", message_id="")
        assert await retry_chat.task.result(timeout=3) == "synthetic answer"
    assert [row.content for row in user_rows(retry_chat)] == ["original", "different", "anonymous", "anonymous"]

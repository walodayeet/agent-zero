"""Regression tests for Pass 25 fixes.

1. helpers/task_runtime.py tail_text: non-positive limit must not return the whole text.
2. helpers/guids.py generate_id: non-positive/invalid length must not yield an empty id.
3. helpers/images.py compress_image: alpha/16-bit modes and non-positive max_pixels.
4. helpers/localization.py: non-string/non-datetime inputs must not raise or log errors.
5. helpers/message_queue.py: malformed queued items must not lose the drained batch.
6. api/message_queue_add.py: null text / string attachments must not 500.
7. helpers/defer.py execute_inside: BaseException must resolve the caller's future.
8. helpers/history.py from_dict: legacy/foreign payloads must stay loadable.
"""

import asyncio
import io

import pytest
from PIL import Image
from unittest.mock import MagicMock, patch


# ---------------------------------------------------------------- task_runtime
def test_tail_text_non_positive_limit():
    from helpers.task_runtime import tail_text

    assert tail_text("abcdef", 0) == ""
    assert tail_text("abcdef", -3) == ""
    assert tail_text("abcdef", 3) == "def"
    assert tail_text("abc", 10) == "abc"


# ---------------------------------------------------------------------- guids
def test_generate_id_never_empty():
    from helpers.guids import generate_id

    assert len(generate_id()) == 8
    assert len(generate_id(0)) == 8
    assert len(generate_id(-5)) == 8
    assert len(generate_id("nope")) == 8
    assert len(generate_id(4)) == 4


# --------------------------------------------------------------------- images
def _png(mode: str, size=(8, 8), fmt: str = "PNG") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size).save(buf, fmt)
    return buf.getvalue()


@pytest.mark.parametrize("mode", ["LA", "RGBA", "P"])
def test_compress_image_alpha_modes(mode):
    from helpers.images import compress_image

    data = compress_image(_png(mode))
    assert Image.open(io.BytesIO(data)).mode in ("RGB", "L")


def test_compress_image_16bit_mode():
    from helpers.images import compress_image

    data = compress_image(_png("I;16", fmt="TIFF"))
    assert Image.open(io.BytesIO(data)).mode in ("RGB", "L")


def test_compress_image_non_positive_budget():
    from helpers.images import compress_image

    data = compress_image(_png("RGB", (64, 64)), max_pixels=0)
    out = Image.open(io.BytesIO(data))
    assert out.width > 0 and out.height > 0
    assert out.width * out.height <= 256_000


# --------------------------------------------------------------- localization
def test_localtime_str_rejects_non_strings_quietly(capsys):
    from helpers.localization import Localization

    loc = Localization.get()
    assert loc.localtime_str_to_utc_dt(1730000000) is None
    assert loc.localtime_str_to_utc_dt(datetime_now()) is None
    assert loc.localtime_str_to_utc_dt("   ") is None
    assert "Error converting localtime string" not in capsys.readouterr().out


def datetime_now():
    from datetime import datetime

    return datetime(2026, 1, 2, 3, 4, 5)


def test_utc_converters_reject_non_datetimes():
    from helpers.localization import Localization

    loc = Localization.get()
    assert loc.utc_dt_to_localtime_str("2026-01-02T03:04:05") is None
    assert loc.serialize_datetime(1730000000) is None


def test_set_timezone_non_string_keeps_current(capsys):
    from helpers.localization import Localization

    loc = Localization.get()
    before = loc.get_timezone()
    loc.set_timezone(5)  # type: ignore[arg-type]
    assert loc.get_timezone() == before
    loc.set_timezone(None)  # type: ignore[arg-type]
    assert loc.get_timezone() == before


# ------------------------------------------------------------- message_queue
def _queue_context(queue, monkeypatch=None):
    from agent import AgentContext

    ctx = MagicMock(id="queue-fixture")
    if monkeypatch is not None:
        monkeypatch.setitem(AgentContext._contexts, ctx.id, ctx)
    store = {"message_queue": queue}
    ctx.get_data.side_effect = lambda key, default=None: store.get(key, default)
    ctx.set_data.side_effect = lambda key, value: store.__setitem__(key, value)
    ctx.set_output_data.side_effect = lambda key, value: None
    ctx.communicate_human = MagicMock()
    ctx.log = MagicMock()
    return ctx, store


def test_send_all_aggregated_survives_malformed_items(monkeypatch):
    from helpers import message_queue as mq

    ctx, store = _queue_context(
        [
            {"id": "1", "seq": 1, "text": "hello", "attachments": []},
            "garbage",
            {"id": "2", "seq": 2, "text": "there", "attachments": "not-a-list"},
        ], monkeypatch,
    )
    with patch("helpers.message_queue.log_user_message") as log_user:
        count = mq.send_all_aggregated(ctx)

    # Only entries that produced content are reported as sent: the garbage entry
    # never became a message, so a `sent_count` including it is a phantom send.
    assert count == 2
    assert store["message_queue"] == []
    assert "hello" in log_user.call_args.args[1]
    assert "there" in log_user.call_args.args[1]
    ctx.communicate_human.assert_called_once()


def test_send_next_ignores_non_dict(monkeypatch):
    from helpers import message_queue as mq

    ctx, store = _queue_context(["garbage"], monkeypatch)
    # Consuming the corrupt entry must not be reported as a sent message: the
    # auto-send caller acts on the return value, and True here meant "a turn
    # started" while nothing was logged or dispatched.
    assert mq.send_next(ctx) is False
    assert not store["message_queue"]
    ctx.communicate_human.assert_not_called()


def test_add_skips_non_string_attachments():
    from helpers import message_queue as mq

    ctx, store = _queue_context([])
    item = mq.add(ctx, "hi", ["a.png", None, {"bad": 1}, ""])  # type: ignore[list-item]
    assert item["text"] == "hi"
    assert item["attachments"] == [f"{mq.UPLOAD_FOLDER}/a.png"]
    assert store["message_queue"][0]["id"] == item["id"]


# ------------------------------------------------------------ message_queue api
def test_message_queue_add_api_validates_payload():
    import api.message_queue_add as module

    ctx = MagicMock()
    ctx.id = "ctx-1"
    handler = module.MessageQueueAdd(agent=None) if False else module.MessageQueueAdd.__new__(module.MessageQueueAdd)

    with patch.object(module.AgentContext, "use", return_value=ctx), patch.object(
        module.mq, "add", wraps=module.mq.add
    ) as add_mock, patch.object(module, "mark_dirty_for_context"), patch.object(
        module.mq, "get_queue", return_value=[]
    ):
        # Seed the real queue helpers with a lightweight store.
        store = {"message_queue": []}
        ctx.get_data.side_effect = lambda key, default=None: store.get(key, default)
        ctx.set_data.side_effect = lambda key, value: store.__setitem__(key, value)
        ctx.set_output_data.side_effect = lambda key, value: None

        result = asyncio.run(
            handler.process(
                {"context": "ctx-1", "text": None, "attachments": "a.png"},
                request=MagicMock(),
            )
        )

    assert isinstance(result, dict) and result["ok"] is True
    _, args, _ = add_mock.mock_calls[0]
    assert args[0] is ctx
    assert args[1] == ""
    assert args[2] == ["a.png"]


# ---------------------------------------------------------------------- defer
def test_execute_inside_resolves_on_base_exception():
    from helpers.defer import DeferredTask

    def boom():
        raise asyncio.CancelledError("cancelled mid-call")

    async def main():
        task = DeferredTask("probe-cancelled")
        try:
            with pytest.raises(RuntimeError, match="cancelled"):
                await asyncio.wait_for(task.execute_inside(boom), timeout=5)
        finally:
            task.kill(terminate_thread=True)

    asyncio.run(main())


# -------------------------------------------------------------------- history
def test_history_from_dict_accepts_legacy_payload():
    from helpers.history import History

    history = History(agent=MagicMock())
    legacy = {
        "counter": 3,
        "topics": [{"summary": "", "messages": [{"ai": True, "content": "hi"}]}],
    }
    History.from_dict(legacy, history)
    assert history.counter == 3
    assert len(history.topics) == 1
    assert history.topics[0].messages[0].ai is True
    assert history.current.messages == []
    assert history.bulks == []


def test_message_from_dict_without_ai_key():
    from helpers.history import Message

    msg = Message.from_dict({"content": "hello"}, history=MagicMock())
    assert msg.ai is False
    assert msg.content == "hello"
    assert msg.sequence == 0

    msg = Message.from_dict(
        {"ai": True, "content": "x", "sequence": "7", "tokens": "12"}, history=MagicMock()
    )
    assert msg.sequence == 7
    assert msg.tokens == 12


def test_record_from_dict_unknown_cls_falls_back_to_message():
    from helpers.history import Message, Record

    record = Record.from_dict({"_cls": "HumanMessage", "content": "x"}, history=MagicMock())
    assert isinstance(record, Message)


def test_bulk_and_history_from_dict_missing_keys():
    from helpers.history import Bulk, History

    history = History(agent=MagicMock())
    bulk = Bulk.from_dict({}, history)
    assert bulk.summary == ""
    assert bulk.records == []

    History.from_dict({"current": "not-a-dict"}, history)
    assert history.current.messages == []


# ------------------------------------------------- review follow-ups (pass 25b)
def test_send_all_aggregated_filters_non_string_attachments(monkeypatch):
    from helpers import message_queue as mq

    ctx, store = _queue_context(
        [
            {
                "id": "1",
                "seq": 1,
                "text": "hi",
                "attachments": [{"name": "x.png"}, None, 7, "/ok.png"],
            }
        ], monkeypatch,
    )
    with patch("helpers.message_queue.log_user_message") as log_user:
        count = mq.send_all_aggregated(ctx)

    assert count == 1
    assert store["message_queue"] == []
    assert log_user.call_args.args[2] == ["/ok.png"]


def test_log_user_message_ignores_non_string_paths():
    from helpers import message_queue as mq

    ctx = MagicMock()
    mq.log_user_message(ctx, "hi", [{"bad": 1}, "/a.png"])  # must not raise
    assert ctx.log.log.call_args.kwargs["kvps"] == {"attachments": ["a.png"]}


def test_compress_image_applies_exif_orientation():
    from helpers.images import compress_image

    img = Image.new("RGB", (8, 4), (10, 200, 30))
    exif = img.getexif()
    exif[274] = 6  # rotate 90 CW
    buf = io.BytesIO()
    img.save(buf, "JPEG", exif=exif)

    out = Image.open(io.BytesIO(compress_image(buf.getvalue())))
    assert out.size == (4, 8)


def test_compress_image_transparency_becomes_white():
    from helpers.images import compress_image

    rgba = Image.new("RGBA", (4, 4), (0, 0, 0, 0))
    buf = io.BytesIO()
    rgba.save(buf, "PNG")

    out = Image.open(io.BytesIO(compress_image(buf.getvalue()))).convert("RGB")
    r, g, b = out.getpixel((0, 0))
    assert min(r, g, b) > 200  # transparent area composited on white, not black


def test_record_from_dict_infers_shape():
    from helpers.history import Bulk, Message, Record, Topic

    history = MagicMock()
    assert isinstance(Record.from_dict({"records": [], "summary": "s"}, history), Bulk)
    assert isinstance(Record.from_dict({"messages": [], "summary": "t"}, history), Topic)
    plain = Record.from_dict({"content": "hello"}, history)
    assert isinstance(plain, Message) and plain.content == "hello"


def test_load_chat_returns_none_when_deserialize_fails(tmp_path, monkeypatch):
    import helpers.persist_chat as persist_chat

    chat_file = tmp_path / "chat.json"
    chat_file.write_text('{"id": "x"}', encoding="utf-8")

    monkeypatch.setattr(persist_chat, "_get_chat_file_path", lambda ctxid: str(chat_file))
    monkeypatch.setattr(persist_chat.files, "exists", lambda path: True)
    monkeypatch.setattr(
        persist_chat, "_deserialize_context", MagicMock(side_effect=KeyError("history"))
    )

    assert persist_chat.load_chat("broken") is None


def test_batch_send_restores_messages_when_dispatch_fails(monkeypatch):
    """Pop-before-dispatch lost the whole batch on any raise.

    The queue was already empty and the user row already logged, so the messages
    were gone with no retry.
    """
    from helpers import message_queue as mq

    ctx, store = _queue_context([], monkeypatch)
    for text in ("m0", "m1", "m2"):
        store.setdefault("message_queue", []).append(
            {"id": text, "seq": 1, "text": text, "attachments": []}
        )
    ctx.communicate_human.side_effect = RuntimeError("dispatch died")

    with pytest.raises(RuntimeError):
        mq.send_all_aggregated(ctx)

    assert [i["text"] for i in store["message_queue"]] == ["m0", "m1", "m2"]


def test_send_next_restores_the_item_when_dispatch_fails(monkeypatch):
    from helpers import message_queue as mq

    ctx, store = _queue_context([], monkeypatch)
    store["message_queue"] = [{"id": "a", "seq": 1, "text": "only", "attachments": []}]
    ctx.communicate_human.side_effect = RuntimeError("nope")

    with pytest.raises(RuntimeError):
        mq.send_next(ctx)

    assert [i["text"] for i in store["message_queue"]] == ["only"]

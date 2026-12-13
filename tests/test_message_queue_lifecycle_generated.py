"""Generated lifecycle schedules for the queued-message pipeline.

Every scenario drives the real ``helpers.message_queue`` functions through a real
``AgentContext``; chat persistence is redirected by the shared
``isolated_chat_storage`` fixture, so no live chat file is read or written.

Contract under test:

* a drain call reports success only when a message was actually dispatched;
* an entry that cannot produce a message (non-dict, non-string/empty text with
  no attachments) is consumed and dropped, not turned into a blank turn and not
  reported as sent;
* a valid entry behind a corrupt one is still delivered;
* an injected dispatch failure leaves the popped batch queued, and the queue
  still drains after a save -> unload -> load (cold reload) with ids, order,
  text, sequence and attachment paths intact;
* the queue and the newest log window survive a reload across ``LOG_SIZE``;
* an aggregated batch with no usable content reports zero sent items.

The generated part uses a fixed seed per sequence; counts printed at the end are
the actual executed schedule lengths, not estimates.
"""

from __future__ import annotations

import json
import os
import random
import time

import pytest

from agent import AgentContext, UserMessage
from helpers import message_queue as mq
from helpers import persist_chat
from helpers.persist_chat import LOG_SIZE
from initialize import initialize_agent

DEFAULT_SEEDS = (0xA0, 0x5EED, 0xC0DE, 0x11FE, 0xBEEF)
GENERATED_STEPS = 24


def _seeds() -> tuple[int, ...]:
    """Deterministic seeds, optionally scaled for a bounded replay diagnostic.

    Default is the fixed five-seed gate. `A0_LIFECYCLE_SEEDS=n` extends it with
    deterministic seeds for a one-off high-volume run (clamped to 200); it is
    never required by CI.
    """
    raw = os.environ.get("A0_LIFECYCLE_SEEDS", "").strip()
    if not raw:
        return DEFAULT_SEEDS
    count = max(len(DEFAULT_SEEDS), min(200, int(raw)))
    return DEFAULT_SEEDS + tuple(
        0x1000 + index * 7919 for index in range(count - len(DEFAULT_SEEDS))
    )


class QueueHarness:
    """Real context + a safe admission boundary (no model turn is started)."""

    def __init__(self, ctxid: str):
        self.ctxid = ctxid
        self.sent: list[tuple[str, tuple[str, ...], str]] = []
        self.attempts = 0
        self.fail_next = False
        self.ctx = self._create()

    def _create(self) -> AgentContext:
        ctx = AgentContext(config=initialize_agent(), id=self.ctxid, set_current=False)
        AgentContext._contexts[ctx.id] = ctx
        ctx.communicate_human = self._admit
        return ctx

    def _admit(self, message: UserMessage):
        self.attempts += 1
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("injected dispatch failure")
        self.sent.append((message.message, tuple(message.attachments), message.id))
        return object()

    def queue(self) -> list:
        return mq.get_queue(self.ctx)

    def reload(self) -> None:
        """Save, drop the in-memory context, and hydrate it from disk."""
        persist_chat.save_tmp_chat(self.ctx)
        AgentContext.remove(self.ctxid)
        reloaded = persist_chat.load_chat(self.ctxid)
        assert reloaded is not None, "cold reload did not hydrate the saved chat"
        self.ctx = reloaded
        reloaded.communicate_human = self._admit

    def close(self) -> None:
        AgentContext.remove(self.ctxid)


def _history_text(message) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, dict):
        return " ".join(str(value) for value in content.values())
    return str(content)


def _projection(queue: list) -> list[dict]:
    """The shape ``_sync_output`` publishes to the client."""
    projected = []
    for item in queue:
        text = item["text"]
        projected.append(
            {
                "id": item["id"],
                "seq": item["seq"],
                "text": f"{text[:100]}..." if len(text) > 100 else text,
                "attachments": [str(a).split("/")[-1] for a in item["attachments"]],
                "attachment_count": len(item["attachments"]),
            }
        )
    return projected


def _schedule(seed: int) -> list[tuple]:
    """A deterministic generated schedule, forced to cover the risky paths."""
    rng = random.Random(seed)
    ops: list[tuple] = [
        ("add", f"warm-a-{seed:04x}"),
        ("add", f"warm-b-{seed:04x}"),
        ("inject_failure",),
        ("send_next",),
        ("add", f"warm-c-{seed:04x}"),
        ("inject_failure",),
        ("send_all",),
    ]
    for step in range(GENERATED_STEPS):
        roll = rng.random()
        if roll < 0.36:
            ops.append(("add", f"gen-{seed:04x}-{step}-{rng.randrange(1_000_000)}"))
        elif roll < 0.56:
            ops.append(("send_next",))
        elif roll < 0.70:
            ops.append(("send_all",))
        elif roll < 0.78:
            ops.append(("inject_failure",))
        elif roll < 0.88:
            ops.append(("clear",))
        else:
            ops.append(("save_reload",))
    ops.extend([("add", f"tail-{seed:04x}"), ("save_reload",), ("send_next",), ("send_all",)])
    return ops


def test_generated_drain_schedules_keep_the_queue_honest(isolated_chat_storage):
    seeds = _seeds()
    started = time.perf_counter()
    totals = {"sequences": 0, "steps": 0, "dispatches": 0, "failures": 0, "reloads": 0}
    for seed in seeds:
        harness = QueueHarness(f"gen-life-{seed:04x}")
        model: list[dict] = []
        fail_pending = False
        dispatches = failures = reloads = steps = 0
        try:
            for step, op in enumerate(_schedule(seed)):
                kind = op[0]
                steps += 1
                if kind == "add":
                    mq.add(harness.ctx, op[1], item_id=f"q-{seed:04x}-{step}")
                    item = harness.queue()[-1]
                    model.append(
                        {
                            "id": item["id"],
                            "seq": item["seq"],
                            "text": item["text"],
                            "attachments": item["attachments"],
                        }
                    )
                elif kind == "inject_failure":
                    fail_pending = True
                    harness.fail_next = True
                elif kind == "clear":
                    mq.clear(harness.ctx)
                    model.clear()
                elif kind == "save_reload":
                    harness.reload()
                    reloads += 1
                elif kind == "send_next":
                    if not model:
                        assert mq.send_next(harness.ctx) is False
                    elif fail_pending:
                        with pytest.raises(RuntimeError, match="injected dispatch failure"):
                            mq.send_next(harness.ctx)
                        fail_pending = False
                        failures += 1
                    else:
                        head = model.pop(0)
                        assert mq.send_next(harness.ctx) is True
                        assert harness.sent[-1] == (
                            head["text"],
                            tuple(head["attachments"]),
                            head["id"],
                        )
                        dispatches += 1
                elif kind == "send_all":
                    if not model:
                        assert mq.send_all_aggregated(harness.ctx) == 0
                    elif fail_pending:
                        with pytest.raises(RuntimeError, match="injected dispatch failure"):
                            mq.send_all_aggregated(harness.ctx)
                        fail_pending = False
                        failures += 1
                    else:
                        expected_text = "\n\n---\n\n".join(i["text"] for i in model)
                        expected_attachments: list[str] = []
                        for i in model:
                            for attachment in i["attachments"]:
                                if attachment not in expected_attachments:
                                    expected_attachments.append(attachment)
                        assert mq.send_all_aggregated(harness.ctx) == len(model)
                        assert harness.sent[-1][0] == expected_text
                        assert list(harness.sent[-1][1]) == expected_attachments
                        model.clear()
                        dispatches += 1
                else:  # pragma: no cover - generated schedules only
                    raise AssertionError(kind)

                assert [
                    (i["id"], i["seq"], i["text"], i["attachments"]) for i in harness.queue()
                ] == [
                    (i["id"], i["seq"], i["text"], i["attachments"]) for i in model
                ], f"queue diverged after {kind} (seed={seed:#x} step={step})"
                assert harness.ctx.get_output_data(mq.QUEUE_KEY) == _projection(
                    harness.queue()
                ), f"client mirror diverged after {kind} (seed={seed:#x} step={step})"
                assert len(harness.sent) == dispatches
            while mq.has_queue(harness.ctx):
                assert mq.send_all_aggregated(harness.ctx) > 0
                dispatches += 1
            assert harness.queue() == []
            assert len(harness.sent) == dispatches
        finally:
            harness.close()
        totals["sequences"] += 1
        totals["steps"] += steps
        totals["dispatches"] += dispatches
        totals["failures"] += failures
        totals["reloads"] += reloads

    expected_steps = sum(len(_schedule(seed)) for seed in seeds)
    totals["elapsed_s"] = round(time.perf_counter() - started, 2)
    print(f"generated-lifecycle {json.dumps(totals, sort_keys=True)}")
    assert totals["sequences"] == len(seeds)
    assert totals["steps"] == expected_steps
    assert totals["dispatches"] > 0
    assert totals["failures"] >= 2 * len(seeds)
    assert totals["reloads"] >= 2 * len(seeds)


@pytest.fixture
def queue_chat(isolated_chat_storage):
    harness = QueueHarness("queue-honesty")
    try:
        yield harness
    finally:
        harness.close()


def test_unusable_entries_are_dropped_without_a_false_send(queue_chat):
    """Writer-side corruption: a persisted head entry that cannot form a message.

    Clean HEAD reported ``send_next() == True`` and dispatched a blank turn for
    ``{}`` / ``{"text": 5}``. Every case here must consume the entry, start no
    turn, log no user row, and report "nothing sent".
    """
    harness = queue_chat
    cases = [
        ["junk"],
        [{}],
        [{"id": "y", "seq": 2, "text": "   ", "attachments": []}],
        [{"id": "z", "seq": 3, "text": {"structured": "not a message"}}],
    ]
    for queue in cases:
        harness.ctx.set_data(mq.QUEUE_KEY, queue)
        assert mq.send_next(harness.ctx) is False, queue
        assert harness.attempts == 0, queue
        assert harness.queue() == [], queue
        assert not [row for row in harness.ctx.log.logs if row.type == "user"], queue


def test_send_next_skips_corrupt_head_and_delivers_the_next_message(queue_chat):
    harness = queue_chat
    harness.ctx.set_data(
        mq.QUEUE_KEY,
        ["junk", {"id": "real", "seq": 2, "text": "hi", "attachments": []}],
    )
    assert mq.send_next(harness.ctx) is True
    assert harness.sent == [("hi", (), "real")]
    assert harness.queue() == []


def test_send_all_reports_zero_when_no_message_was_sent(queue_chat):
    harness = queue_chat
    harness.ctx.set_data(mq.QUEUE_KEY, ["junk", {}])
    assert mq.send_all_aggregated(harness.ctx) == 0
    assert harness.attempts == 0
    assert harness.queue() == []
    assert not [row for row in harness.ctx.log.logs if row.type == "user"]


def test_send_all_mixed_batch_reports_only_sent_items(queue_chat):
    """A dropped malformed entry must not be counted as a sent message.

    The pre-existing mixed-batch contract counted every popped entry. That is
    deliberately changed here: the API/connector surface exposes ``sent_count``
    to users, and counting entries that produced no content reports phantom
    sends. Valid entries in the same batch are still delivered exactly once.
    """
    harness = queue_chat
    harness.ctx.set_data(
        mq.QUEUE_KEY,
        [
            {"id": "a", "seq": 1, "text": "hello", "attachments": []},
            "junk",
            {"id": "b", "seq": 2, "text": "there", "attachments": []},
        ],
    )
    assert mq.send_all_aggregated(harness.ctx) == 2
    assert harness.sent[0][0] == "hello\n\n---\n\nthere"
    assert harness.attempts == 1
    assert harness.queue() == []


def test_legacy_scalar_text_and_string_attachment_are_recovered(queue_chat):
    """Recoverable legacy shapes must not be dropped as corruption.

    Older writers dispatched a numeric ``text`` through ``str()``; a single
    string ``attachments`` value was one filename, not a list. Both stay
    sendable, while an empty entry is still not turned into a blank turn.
    """
    harness = queue_chat
    harness.ctx.set_data(mq.QUEUE_KEY, [{"id": "n", "seq": 1, "text": 42}])
    assert mq.send_next(harness.ctx) is True
    assert harness.sent[-1][0] == "42"
    assert harness.queue() == []

    harness.ctx.set_data(
        mq.QUEUE_KEY, [{"id": "legacy", "seq": 2, "attachments": "older.txt"}]
    )
    assert mq.send_next(harness.ctx) is True
    assert harness.sent[-1][0] == ""
    assert harness.sent[-1][1] == ("older.txt",)
    assert harness.queue() == []


def test_mixed_batch_warns_about_every_dropped_entry(queue_chat, monkeypatch):
    """Dropping is permanent, so it must be visible even in a mixed batch."""
    harness = queue_chat
    warnings: list[str] = []
    monkeypatch.setattr(
        mq.PrintStyle, "warning", staticmethod(lambda text: warnings.append(text))
    )
    harness.ctx.set_data(
        mq.QUEUE_KEY,
        [{"id": "a", "seq": 1, "text": "ok"}, "junk", {"id": "b", "seq": 2}],
    )
    assert mq.send_all_aggregated(harness.ctx) == 1
    assert harness.attempts == 1
    assert any("dropped 2 unusable" in text for text in warnings), warnings


@pytest.mark.asyncio
async def test_missing_id_is_reported_after_commit_on_http_and_ws(queue_chat):
    """A dispatched entry without an id must still report the id it was sent with."""
    import threading

    from api.message_queue_send import MessageQueueSend
    from plugins._a0_connector.api.ws_connector import WsConnector

    harness = queue_chat
    harness.ctx.set_data(mq.QUEUE_KEY, [{"seq": 1, "text": "no-id"}])
    response = await MessageQueueSend(None, threading.RLock()).process(
        {"context": harness.ctx.id}, None
    )
    assert response["ok"] is True
    assert response["sent_item_id"]
    assert harness.attempts == 1
    assert harness.sent[-1][2] == response["sent_item_id"]

    harness.ctx.set_data(mq.QUEUE_KEY, [{"seq": 2, "text": "ws-no-id"}])
    result = await WsConnector(None, threading.RLock())._handle_message_queue_send(
        {"context_id": harness.ctx.id}, "queue-no-id-sid"
    )
    assert result["status"] == "sent"
    assert result["sent_item_id"]
    assert harness.attempts == 2
    assert harness.sent[-1][2] == result["sent_item_id"]


@pytest.mark.asyncio
async def test_http_and_connector_surfaces_report_the_same_real_count(queue_chat):
    """Drive the real queue API and connector handlers, not just the module."""
    import threading

    from api.message_queue_send import MessageQueueSend
    from plugins._a0_connector.api.ws_connector import WsConnector

    harness = queue_chat
    harness.ctx.set_data(
        mq.QUEUE_KEY,
        [
            {"id": "n", "seq": 1, "text": 42},
            {"id": "bad", "seq": 2},
            {"id": "s", "seq": 3, "text": "keep", "attachments": "legacy.txt"},
        ],
    )
    response = await MessageQueueSend(None, threading.RLock()).process(
        {"context": harness.ctx.id, "send_all": True}, None
    )
    assert response["ok"] is True
    assert response["sent_count"] == 2
    assert harness.sent[-1][0] == "42\n\n---\n\nkeep"
    assert list(harness.sent[-1][1]) == ["legacy.txt"]
    assert harness.queue() == []

    harness.ctx.set_data(
        mq.QUEUE_KEY, [{"id": "num", "seq": 4, "text": 7}]
    )
    response = await MessageQueueSend(None, threading.RLock()).process(
        {"context": harness.ctx.id, "item_id": "num"}, None
    )
    assert response["ok"] is True and response["sent_item_id"] == "num"
    assert harness.sent[-1][0] == "7"

    harness.ctx.set_data(
        mq.QUEUE_KEY,
        [{"id": "n2", "seq": 5, "text": 8}, {"id": "bad2", "seq": 6}],
    )
    result = await WsConnector(None, threading.RLock())._handle_message_queue_send(
        {"context_id": harness.ctx.id, "send_all": True}, "queue-test-sid"
    )
    assert result["status"] == "sent"
    assert result["sent_count"] == 1
    assert harness.sent[-1][0] == "8"
    assert harness.queue() == []


def test_send_all_counts_none_entries_as_dropped(queue_chat, monkeypatch):
    harness = queue_chat
    warnings: list[str] = []
    monkeypatch.setattr(
        mq.PrintStyle, "warning", staticmethod(lambda text: warnings.append(text))
    )
    harness.ctx.set_data(
        mq.QUEUE_KEY, [{"id": "a", "seq": 1, "text": "ok"}, None, "junk"]
    )
    assert mq.send_all_aggregated(harness.ctx) == 1
    assert harness.attempts == 1
    assert harness.queue() == []
    assert any("dropped 2 unusable" in text for text in warnings), warnings


def test_send_all_all_none_batch_reports_zero_and_warns(queue_chat, monkeypatch):
    harness = queue_chat
    warnings: list[str] = []
    monkeypatch.setattr(
        mq.PrintStyle, "warning", staticmethod(lambda text: warnings.append(text))
    )
    harness.ctx.set_data(mq.QUEUE_KEY, [None, None])
    assert mq.send_all_aggregated(harness.ctx) == 0
    assert harness.attempts == 0
    assert harness.queue() == []
    assert any("dropped 2 unusable" in text for text in warnings), warnings


@pytest.mark.asyncio
async def test_single_send_drops_none_head_with_a_warning(queue_chat, monkeypatch):
    """HTTP/WS single-send must warn when it pops a None entry, not treat it as empty."""
    import threading

    from api.message_queue_send import MessageQueueSend
    from plugins._a0_connector.api.ws_connector import WsConnector

    harness = queue_chat
    warnings: list[str] = []
    monkeypatch.setattr(
        mq.PrintStyle, "warning", staticmethod(lambda text: warnings.append(text))
    )

    harness.ctx.set_data(mq.QUEUE_KEY, [None])
    response = await MessageQueueSend(None, threading.RLock()).process(
        {"context": harness.ctx.id}, None
    )
    assert getattr(response, "status_code", None) == 404
    assert harness.attempts == 0
    assert harness.queue() == []
    assert any("unusable queued entry" in text for text in warnings), warnings

    warnings.clear()
    harness.ctx.set_data(mq.QUEUE_KEY, [None])
    result = await WsConnector(None, threading.RLock())._handle_message_queue_send(
        {"context_id": harness.ctx.id}, "none-head-sid"
    )
    payload = result.as_result(
        handler_id="connector_message_queue_send", fallback_correlation_id=None
    )
    assert payload["ok"] is False
    assert harness.attempts == 0
    assert harness.queue() == []
    assert any("unusable queued entry" in text for text in warnings), warnings


def test_send_next_does_not_drain_a_post_reset_item(isolated_chat_storage):
    """A stale drain that lost a reset race must not admit a fresh item."""
    harness = QueueHarness("stale-drain")
    original_sync = mq._sync_output
    fired = {"once": False}
    try:
        mq.add(harness.ctx, "old", item_id="old")
        harness.ctx.set_data(
            mq.QUEUE_KEY,
            ["junk", {"id": "old", "seq": 2, "text": "old", "attachments": []}],
        )

        def reset_then_queue_fresh(context):
            original_sync(context)
            if not fired["once"]:
                fired["once"] = True
                context.reset()
                mq.add(context, "fresh", item_id="fresh")

        mq._sync_output = reset_then_queue_fresh
        # Two safe outcomes exist: the stale attempt either aborts on the changed
        # chat or finds only the dropped entry. Either way it must never admit the
        # freshly queued post-reset item.
        try:
            mq.send_next(harness.ctx)
        except RuntimeError as exc:
            assert "Chat changed" in str(exc)
        assert harness.attempts == 0
        assert [item["id"] for item in harness.queue()] == ["fresh"]
    finally:
        mq._sync_output = original_sync
        harness.close()


def test_send_next_sends_one_message_and_leaves_later_adds_queued(queue_chat):
    harness = queue_chat
    original_sync = mq._sync_output
    try:
        harness.ctx.set_data(
            mq.QUEUE_KEY, [{"id": "one", "seq": 1, "text": "one", "attachments": []}]
        )
        fired = {"once": False}

        def add_late(context):
            original_sync(context)
            if not fired["once"]:
                fired["once"] = True
                mq.add(context, "late", item_id="late")

        mq._sync_output = add_late
        assert mq.send_next(harness.ctx) is True
        assert harness.sent == [("one", (), "one")]
        assert [item["id"] for item in harness.queue()] == ["late"]
    finally:
        mq._sync_output = original_sync


def test_dispatch_failure_then_cold_reload_delivers_the_popped_item_once(isolated_chat_storage):
    harness = QueueHarness("failure-then-reload")
    try:
        mq.add(harness.ctx, "sticky", item_id="sticky")
        harness.fail_next = True
        with pytest.raises(RuntimeError, match="injected dispatch failure"):
            mq.send_next(harness.ctx)
        assert [i["id"] for i in harness.queue()] == ["sticky"]

        harness.reload()
        assert [i["id"] for i in harness.queue()] == ["sticky"]

        assert mq.send_next(harness.ctx) is True
        assert harness.sent == [("sticky", (), "sticky")]
        assert harness.attempts == 2
        assert harness.queue() == []
    finally:
        harness.close()


def test_cold_restart_preserves_queue_history_and_log_window(
    isolated_chat_storage, tmp_path
):
    harness = QueueHarness("life-threshold")
    attachment = tmp_path / "evidence.txt"
    attachment.write_bytes(b"payload")
    try:
        ctx = harness.ctx
        ctx.agent0.hist_add_user_message(UserMessage("earlier question", id="hist-user"))
        ctx.agent0.hist_add_ai_response("earlier answer")
        rows = LOG_SIZE + 3
        for index in range(rows):
            ctx.log.log(type="user", heading="", content=f"row-{index}", id=f"row-{index}")
        mq.add(ctx, "first queued", [str(attachment)], item_id="q-first")
        mq.add(ctx, "second queued", item_id="q-second")
        history_before = [
            (getattr(message, "id", ""), _history_text(message))
            for message in ctx.agent0.history.current.messages
        ]

        harness.fail_next = True
        with pytest.raises(RuntimeError, match="injected dispatch failure"):
            mq.send_next(ctx)
        assert [i["id"] for i in harness.queue()] == ["q-first", "q-second"]
        assert harness.sent == []

        kept_ids = [row.id for row in ctx.log.logs]
        harness.reload()
        ctx = harness.ctx
        assert len(ctx.log.logs) == LOG_SIZE
        # Exact newest-window projection: the failed attempt above also wrote a
        # user row, so compare against the ids actually present before saving.
        assert [row.id for row in ctx.log.logs] == kept_ids[-LOG_SIZE:]
        assert [i["id"] for i in harness.queue()] == ["q-first", "q-second"]
        assert [i["text"] for i in harness.queue()] == ["first queued", "second queued"]
        assert harness.queue()[0]["attachments"] == [str(attachment)]
        history_after = [
            (getattr(message, "id", ""), _history_text(message))
            for message in ctx.agent0.history.current.messages
        ]
        assert history_after == history_before

        while mq.has_queue(ctx):
            assert mq.send_all_aggregated(ctx) > 0
        assert harness.sent[0][0] == "first queued\n\n---\n\nsecond queued"
        assert harness.sent[0][1] == (str(attachment),)
        assert harness.queue() == []
    finally:
        harness.close()

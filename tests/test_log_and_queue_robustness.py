from pathlib import Path
import threading

"""Log write-back, progress persistence, and queue robustness.

Every case here was a real failure: a reset racing a log write raised IndexError
inside `Log._log`, the persisted progress cursor was never restored (and could point
past the truncated log), and a single malformed queue entry broke the whole sync.
"""

import pytest

from helpers import message_queue as mq
from helpers.log import Log
from helpers.persist_chat import (
    LOG_SIZE,
    _deserialize_log,
    _serialize_log,
)


def test_stale_write_back_after_reset_does_not_raise():
    log = Log()
    log.log(type="info", heading="first", content="x")
    log.reset()
    # A concurrent reset truncated the log; the pending write-back must be dropped.
    log._update_item(no=5, heading="late")
    assert len(log.logs) == 0


def test_failed_row_update_cannot_overwrite_a_reused_slot_after_reset(monkeypatch):
    log = Log()
    old = log.log(type="user", content="old", id="old")
    entered, release = threading.Event(), threading.Event()
    mask = log._mask_recursive

    def pause_failure_heading(value):
        if value == "Message not sent":
            entered.set()
            assert release.wait(5)
        return mask(value)

    monkeypatch.setattr(log, "_mask_recursive", pause_failure_heading)
    worker = threading.Thread(target=old.update, kwargs={"heading": "Message not sent", "admission_failed": True})
    worker.start()
    try:
        assert entered.wait(5)
        log.reset()
        new = log.log(type="user", content="new", id="new")
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert new.no == old.no and new.heading == "" and not new.kvps


def test_normal_log_still_writes():
    log = Log()
    log.log(type="info", heading="first", content="c")
    assert len(log.logs) == 1
    assert log.logs[0].heading == "first"


def test_progress_round_trips():
    log = Log()
    for i in range(4):
        log.log(type="info", heading=f"h{i}")
    log.set_progress("Working on step 3", 3, True)

    data = _serialize_log(log)
    assert data["progress"] == "Working on step 3"
    assert data["progress_no"] == 3
    assert data["progress_active"] is True

    restored = _deserialize_log(data)
    assert restored.progress == "Working on step 3"
    assert restored.progress_no == 3
    assert restored.progress_active is True


def test_progress_cursor_is_clamped_into_the_truncated_log():
    # `_serialize_log` keeps only the last LOG_SIZE items and renumbers them from 0,
    # so a cursor from the full log can sit past the end and never be cleared.
    data = {
        "guid": "g",
        "progress": "icon://chat A0: Responding",
        "progress_no": LOG_SIZE + 2,
        "progress_active": True,
        "logs": [
            {"type": "info", "heading": f"h{i}", "content": "", "kvps": None,
             "timestamp": 1.0, "agentno": 0, "id": None}
            for i in range(LOG_SIZE)
        ],
    }
    restored = _deserialize_log(data)
    assert len(restored.logs) == LOG_SIZE
    assert restored.progress_no == LOG_SIZE, "cursor must be clamped into range"


def test_unspecified_progress_never_moves_the_cursor_backwards():
    log = Log()
    for i in range(5):
        log.log(type="info", heading=f"h{i}")
    log.set_progress("active", 4, True)
    log.set_progress("still active")  # no=0 means "unspecified"
    assert log.progress_no >= 4


class _Ctx:
    def __init__(self):
        self.data: dict = {}
        self.out: dict = {}

    def get_data(self, key):
        return self.data.get(key)

    def set_data(self, key, value):
        self.data[key] = value

    def set_output_data(self, key, value):
        self.out[key] = value


def test_clear_waits_for_inflight_queue_write(monkeypatch):
    ctx = _Ctx()
    ctx.id = "queue-clear-race"
    monkeypatch.setattr("helpers.secret_paste.stash_pasted_secrets", lambda text, _id: (text, []))
    ctx.set_data(mq.QUEUE_KEY, [{"id": "old", "text": "old"}])
    entered, release, cleared = threading.Event(), threading.Event(), threading.Event()
    original = ctx.set_data
    def set_data(key, value):
        if key == mq.QUEUE_KEY and threading.current_thread().name == "adder":
            entered.set()
            assert release.wait(5)
        original(key, value)
    ctx.set_data = set_data
    add = threading.Thread(target=lambda: mq.add(ctx, "new", item_id="new"), name="adder")
    clear = threading.Thread(target=lambda: (mq.clear(ctx), cleared.set()))
    add.start()
    assert entered.wait(5)
    clear.start()
    assert not cleared.wait(0.05)
    release.set()
    add.join(5)
    clear.join(5)
    assert not add.is_alive() and not clear.is_alive() and cleared.is_set()
    assert mq.get_queue(ctx) == []
    assert ctx.out[mq.QUEUE_KEY] == []


def test_clear_waits_for_inflight_output_snapshot():
    ctx = _Ctx()
    ctx.set_data(mq.QUEUE_KEY, [{"id": "old", "text": "old"}])
    entered, release = threading.Event(), threading.Event()
    original = ctx.set_output_data
    def set_output(key, value):
        if threading.current_thread().name == "publisher":
            entered.set()
            assert release.wait(5)
        original(key, value)
    ctx.set_output_data = set_output
    publisher = threading.Thread(target=lambda: mq._sync_output(ctx), name="publisher")
    cleared = threading.Event()
    clear = threading.Thread(target=lambda: (mq.clear(ctx), cleared.set()))
    publisher.start()
    assert entered.wait(5)
    clear.start()
    assert not cleared.wait(0.05)
    release.set()
    publisher.join(5)
    clear.join(5)
    assert not publisher.is_alive() and not clear.is_alive()
    assert mq.get_queue(ctx) == []
    assert ctx.out[mq.QUEUE_KEY] == []


def test_get_queue_returns_a_copy():
    ctx = _Ctx()
    ctx.set_data(mq.QUEUE_KEY, [{"id": "a", "text": "x", "seq": 1, "attachments": []}])
    snapshot = mq.get_queue(ctx)
    snapshot.append({"id": "b"})
    assert len(ctx.get_data(mq.QUEUE_KEY)) == 1, "callers must not mutate stored state"


def test_pop_first_does_not_mutate_a_taken_snapshot():
    ctx = _Ctx()
    ctx.set_data(
        mq.QUEUE_KEY,
        [
            {"id": "a", "text": "x", "seq": 1, "attachments": []},
            {"id": "b", "text": "y", "seq": 2, "attachments": []},
        ],
    )
    snapshot = ctx.get_data(mq.QUEUE_KEY)
    mq.pop_first(ctx)
    assert len(snapshot) == 2
    assert len(ctx.get_data(mq.QUEUE_KEY)) == 1


@pytest.mark.parametrize(
    "queue",
    [
        [{"id": "a"}],
        [{"text": "ok", "id": "b", "seq": 2}],
        ["not-a-dict"],
        [{"id": "c", "text": "x" * 150, "seq": 3, "attachments": ["/p/f.png"]}],
    ],
)
def test_sync_output_tolerates_malformed_entries(queue):
    ctx = _Ctx()
    ctx.set_data(mq.QUEUE_KEY, queue)
    mq._sync_output(ctx)  # must not raise
    assert isinstance(ctx.out[mq.QUEUE_KEY], list)


def test_offload_failure_keeps_head_and_tail(monkeypatch):
    """A failed offload must not silently drop the middle of a long result."""
    from helpers import task_runtime
    from helpers.parallel_tools import ParallelJob

    job = ParallelJob(
        id="t1",
        parent_context_id="c",
        index=0,
        tool_name="x",
        tool_args={},
        kind="tool",
    )
    job.result = "HEAD" + ("y" * 40000) + "TAIL-MARKER"

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(task_runtime.os, "makedirs", boom)
    task_runtime.ensure_offload(job)

    assert job.result_path is None
    assert "HEAD" in job.preview
    assert "TAIL-MARKER" in job.preview, "the tail of a long log must survive"
    assert "offload failed" in job.preview
    assert job.error


def test_reset_clears_the_progress_cursor():
    """Item numbering restarts at 0 on reset, so the cursor must too.

    Leaving the pre-reset value made every later `item.no >= progress_no` check
    false, so the chat stayed stuck on "Waiting for input" for the rest of its life.
    """
    log = Log()
    for i in range(5):
        log.log(type="info", heading=f"h{i}")
    log.set_progress("busy", 4, True)

    log.reset()
    assert log.progress_no == 0

    for i in range(3):
        log.log(type="info", heading=f"new{i}", update_progress="persistent")
    assert log.progress != "Waiting for input", "progress must advance after a reset"


def test_output_data_cannot_shadow_canonical_fields():
    """`output_data` is free-form and persists across resets.

    Spreading it after the canonical keys let a stale `output_data["name"]`
    permanently override a real rename — and `id`/`running`/`paused` the same way.
    """
    source = (Path(__file__).resolve().parents[1] / "agent.py").read_text(
        encoding="utf-8"
    )
    start = source.index("    def output(self):")
    end = source.index("\n    @staticmethod", start)
    body = source[start:end]

    assert "**self.output_data," in body
    # output_data must be spread BEFORE the canonical keys.
    assert body.index("**self.output_data,") < body.index('"name": self.name,')


def test_notification_version_is_monotonic():
    """The cursor is `len(updates)`; trimming must never shrink it."""
    from helpers.notification import (
        NotificationManager,
        NotificationPriority,
        NotificationType,
    )

    manager = NotificationManager(max_notifications=3)
    for index in range(5):
        manager.add_notification(
            type=NotificationType.INFO,
            priority=NotificationPriority.NORMAL,
            message=f"n{index}",
        )

    assert len(manager.notifications) == 3
    # The cursor contract is the monotonic event counter, NOT len(updates): the
    # front of `updates` is pruned once it grows past `max_notifications * 4`, so
    # those two only coincide before the first prune.
    assert version_of(manager) == manager._next_event
    payload, _guid, version = manager.output_with_state(0)
    assert version == manager._next_event
    assert version >= 5
    assert [item["message"] for item in payload] == ["n2", "n3", "n4"]


def test_queue_consumers_survive_malformed_entries():
    """The drain pops FIRST, so a KeyError there loses every queued message."""
    ctx = _Ctx()
    ctx.set_data(
        mq.QUEUE_KEY,
        [{"id": "a"}, "junk", {"id": "b", "text": "hi", "seq": 2}],
    )

    drained = []
    while mq.has_queue(ctx):
        drained.append(mq.pop_first(ctx))

    text = "\n\n---\n\n".join(
        i["text"]
        for i in drained
        if isinstance(i, dict) and isinstance(i.get("text"), str) and i["text"]
    )
    assert text == "hi"

    ctx.set_data(mq.QUEUE_KEY, [{"id": "a"}, "junk", {"id": "b", "text": "x"}])
    mq.pop_item(ctx, "a")
    mq.remove(ctx, "b")
    assert "junk" in ctx.get_data(mq.QUEUE_KEY)


def test_notification_sources_keep_the_cursor_and_read_state_sane():
    """Guards the notification-store invariants that were broken.

    - a toast timing out must NOT mark the notification read (only a user action)
    - `_enforce_limit`/trim must not renumber the append-only cursor space
    - the re-asserted optimistic read must retire once the server confirms
    """
    source = (
        Path(__file__).resolve().parents[1]
        / "webui/components/notifications/notification-store.js"
    ).read_text(encoding="utf-8")

    # 1. Timeout must not imply "read".
    assert "if (removedByUser && toast?.id) {" in source
    assert "removedByUser || toast.priority <= NotificationPriority.NORMAL" not in source

    # 2. Optimistic reads retire on confirmation.
    assert "this._pendingRead.delete(notification.id);" in source
    # ...and are cleared when the server resets (guid change).
    assert "this._pendingRead?.clear();" in source

    # 3. Trimming keeps unread entries.
    # Unread entries survive regardless of age; only READ ones expire.
    assert "n.read && timeToMs(n.timestamp) <= oneHourAgo" in source


def test_notification_cursor_delivers_past_the_cap():
    """A client at the cap must still receive new notifications.

    `updates` used to hold indices into `notifications`, which `_enforce_limit`
    renumbered, so every index at or past the trimmed length was skipped: a live
    client at the cap received NO further notifications until the guid changed.
    """
    from helpers.notification import (
        NotificationManager,
        NotificationPriority,
        NotificationType,
    )

    manager = NotificationManager(max_notifications=5)
    for index in range(5):
        manager.add_notification(
            type=NotificationType.INFO,
            priority=NotificationPriority.NORMAL,
            message=f"n{index}",
        )

    client_version = manager._next_event
    for index in range(5, 9):
        manager.add_notification(
            type=NotificationType.INFO,
            priority=NotificationPriority.NORMAL,
            message=f"n{index}",
        )

    payload, _guid, version = manager.output_with_state(client_version)
    delivered = [item["message"] for item in payload]

    assert delivered, "a client at the cap must receive the new notifications"
    assert delivered == ["n5", "n6", "n7", "n8"]
    assert version > client_version


def test_notification_item_numbers_are_monotonic():
    from helpers.notification import (
        NotificationManager,
        NotificationPriority,
        NotificationType,
    )

    manager = NotificationManager(max_notifications=3)
    for index in range(6):
        manager.add_notification(
            type=NotificationType.INFO,
            priority=NotificationPriority.NORMAL,
            message=f"n{index}",
        )

    numbers = [item.no for item in manager.notifications]
    assert numbers == sorted(numbers), numbers
    assert len(set(numbers)) == len(numbers), "item numbers must never be reused"


def test_clear_all_drops_the_id_map():
    from helpers.notification import (
        NotificationManager,
        NotificationPriority,
        NotificationType,
    )

    manager = NotificationManager()
    for index in range(3):
        manager.add_notification(
            type=NotificationType.INFO,
            priority=NotificationPriority.NORMAL,
            message=f"n{index}",
        )
    version_before = manager._next_event
    manager.clear_all()

    assert manager._by_id == {}, "cleared notifications must not stay resolvable"
    assert manager._next_event >= version_before, "the version must not rewind"
    payload, _guid, _version = manager.output_with_state(0)
    assert payload == []


def version_of(manager) -> int:
    return manager._next_event


def test_pruned_cursor_still_delivers_surviving_events():
    """The failure mode this rewrite exists to prevent.

    `updates` is pruned from the front. A client holding a version inside that pruned
    window must still receive the surviving NEWER events, never nothing.
    """
    from helpers.notification import (
        NotificationManager,
        NotificationPriority,
        NotificationType,
    )

    manager = NotificationManager(max_notifications=2)
    for index in range(12):
        manager.add_notification(
            type=NotificationType.INFO,
            priority=NotificationPriority.NORMAL,
            message=f"n{index}",
            display_time=60,
        )

    first_event_no = manager.updates[0][0]
    assert first_event_no > 1, "the front of the cursor space must have been pruned"

    for client_version in (0, 1, first_event_no):
        payload, _guid, version = manager.output_with_state(client_version)
        delivered = [item["message"] for item in payload]
        assert delivered, f"client at {client_version} received nothing"
        assert "n11" in delivered
        assert version == manager._next_event


def test_identical_readd_does_not_resurrect_a_read_notification():
    from helpers.notification import (
        NotificationManager,
        NotificationPriority,
        NotificationType,
    )

    manager = NotificationManager()
    first = manager.add_notification(
        type=NotificationType.INFO,
        priority=NotificationPriority.NORMAL,
        message="same",
        id="k",
    )
    first.mark_read()

    identical = manager.add_notification(
        type=NotificationType.INFO,
        priority=NotificationPriority.NORMAL,
        message="same",
        id="k",
    )
    assert identical.read is True, "an identical re-add must not un-read it"

    changed = manager.add_notification(
        type=NotificationType.INFO,
        priority=NotificationPriority.NORMAL,
        message="different",
        id="k",
    )
    assert changed.read is False, "changed content must re-open it"


def test_mark_read_by_ids_normalises_whitespace():
    from helpers.notification import (
        NotificationManager,
        NotificationPriority,
        NotificationType,
    )

    manager = NotificationManager()
    item = manager.add_notification(
        type=NotificationType.INFO,
        priority=NotificationPriority.NORMAL,
        message="x",
    )
    assert manager.mark_read_by_ids([f"  {item.id}  "]) == 1
    assert item.read is True


def test_notification_time_dependent_bindings_read_a_reactive_field():
    """The age tick must bump a field the template can observe.

    `displayVersion`/`displayCache` are module-level `let`s, invisible to Alpine, so
    bumping only those re-derived the memo while every rendered "2m ago" stayed
    frozen. The template binding must read a reactive model field.
    """
    root = Path(__file__).resolve().parents[1]
    store = (root / "webui/components/notifications/notification-store.js").read_text(
        encoding="utf-8"
    )
    modal = (
        root / "webui/components/notifications/notification-modal.html"
    ).read_text(encoding="utf-8")

    assert "_clockVersion: 0," in store, "the clock must live on the reactive model"
    assert "this._clockVersion = (this._clockVersion || 0) + 1;" in store
    assert "const tick = this._clockVersion;" in store, (
        "the label getter must derive from the clock, not just read it"
    )
    assert "ageLabel(notification)" in modal
    assert "formatTimestamp(notification.timestamp)" not in modal


def test_toast_view_identity_is_stable_per_notification():
    """`toastViewFor` runs from `x-data`, which Alpine re-evaluates every tick.

    Bumping a counter there changed an id-less row's toastId on each tick, fighting
    `x-for` keying, so the derived id must be memoised per notification object.
    """
    source = (
        Path(__file__).resolve().parents[1]
        / "webui/components/notifications/notification-store.js"
    ).read_text(encoding="utf-8")

    body = source.split("toastViewFor(notification) {", 1)[1].split("\n  },", 1)[0]
    assert "toastIdFor(notification)" in body, "identity must come from the shared helper"
    assert "++this._toastSeq" not in body, "must not mutate reactive state"
    assert "_toastSeq" not in source, "the second counter must be gone"

    # ONE helper backs the stack and the modal row, so both agree on identity. Two
    # independent counters both starting at 0 collided on `toast-anon-1`.
    helper = source.split("function toastIdFor(notification) {", 1)[1].split("\n}", 1)[0]
    assert "TOAST_VIEW_IDS.get(notification)" in helper
    assert "TOAST_VIEW_IDS.set(notification, derived)" in helper
    assert "toastIdFor" in source.split("addToToastStack(notification) {", 1)[1].split("\n  },", 1)[0]
    assert "toastIdFor" in source.split("addFrontendToastOnly(", 1)[1].split("\n  },", 1)[0]
    assert "toastIdFor" in source.split("toastViewFor(notification) {", 1)[1].split("\n  },", 1)[0]


def test_notification_api_validates_client_fields():
    root = Path(__file__).resolve().parents[1]
    create = (root / "api/notification_create.py").read_text(encoding="utf-8")
    mark = (root / "api/notifications_mark_read.py").read_text(encoding="utf-8")

    # A non-string type reached `.lower()` and raised AttributeError -> HTTP 500.
    assert "(ValueError, TypeError, AttributeError)" in create
    # Priority arrived unvalidated and raised ValueError inside send_notification.
    assert "NotificationPriority[" in create
    # `{"mark_all": "false"}` was truthy and marked EVERY notification read.
    assert 'in {"1", "true", "yes", "on"}' in mark


def test_update_cursor_space_survives_a_restart():
    """A connected client keeps `log_version` = len(updates).

    Restoring the item list with a fresh `[0..N-1]` cursor space while keeping the
    guid left every open tab on a stale cursor: deltas came back empty and the
    answer only appeared after a reload.
    """
    log = Log()
    for i in range(3):
        item = log.log(type="info", heading=f"h{i}")
        item.update(heading=f"h{i}b")  # extra update entries, like real streaming
    space = list(log.updates)
    assert len(space) > len(log.logs)  # streaming appends, not just item creation

    data = _serialize_log(log)
    assert data["updates"] == space

    restored = _deserialize_log(data)
    assert restored.guid == log.guid
    assert restored.updates == space
    assert len(restored.logs) == 3


def test_legacy_log_without_updates_mints_a_new_guid():
    """No saved cursor space means it cannot be reconstructed: force a resync."""
    data = {"guid": "legacy-guid", "logs": [{"type": "info", "heading": "old"}]}

    restored = _deserialize_log(data)
    assert restored.guid != "legacy-guid"
    assert restored.updates == [0]
    assert restored.logs[0].guid == restored.guid


def test_index_cache_touch_preserves_other_chats(tmp_path, monkeypatch):
    """Caching one chat's meta must not truncate the whole index view.

    `_INDEX_META_CACHE is None` used to be replaced with `{}` and then a single
    entry, so the first save after boot made `indexed_chat_outputs()` report one
    chat — every index consumer (subagent child discovery, lazy hydration) went
    blind for the rest of the process.
    """
    from helpers import persist_chat

    index = {
        "version": 1,
        "entries": {
            "chat-a": {"meta": {"id": "chat-a", "name": "A"}},
            "chat-b": {"meta": {"id": "chat-b", "name": "B"}},
        },
    }
    monkeypatch.setattr(persist_chat, "_INDEX_META_CACHE", None)
    monkeypatch.setattr(persist_chat, "_read_chat_index", lambda: index)

    persist_chat._cache_index_meta("chat-c", {"id": "chat-c", "name": "C"})

    rows = {row["id"] for row in persist_chat.indexed_chat_outputs()}
    assert rows == {"chat-a", "chat-b", "chat-c"}

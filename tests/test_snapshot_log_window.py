import os
import asyncio
import threading
from types import SimpleNamespace

import pytest

from helpers.log import Log
from helpers.state_snapshot import _log_window_size, _trim_old_items, _windowed_log_output


@pytest.mark.asyncio
async def test_snapshot_guid_matches_rows_when_reset_interleaves(monkeypatch):
    from helpers import state_snapshot as snapshot

    log = _log(20)
    ctx = SimpleNamespace(id="synthetic", log=log, paused=False, _turn_state="ended")
    old_guid = log.guid
    copied = threading.Event()
    resume = threading.Event()

    class Notifications:
        def output_with_state(self, start=0):
            copied.set()
            assert resume.wait(10)
            return [], "notifications", 0

    monkeypatch.setattr(snapshot.AgentContext, "get", staticmethod(lambda _: ctx))
    monkeypatch.setattr(snapshot.AgentContext, "get_notification_manager", staticmethod(lambda: Notifications()))
    monkeypatch.setattr(snapshot.TaskScheduler, "get", staticmethod(lambda: object()))
    request = snapshot.StateRequestV1(context=ctx.id, log_from=0, notifications_from=0,
                                      timezone="UTC", log_limit=10, log_page_from=0)
    task = asyncio.create_task(asyncio.to_thread(
        lambda: asyncio.run(snapshot.build_snapshot_from_request(request=request, include_collections=False))
    ))
    assert await asyncio.to_thread(copied.wait, 10)
    log.reset()
    assert log.guid != old_guid
    resume.set()
    result = await task
    assert result["log_guid"] == old_guid
    assert [row["content"] for row in result["logs"]] == [f"row {i}" for i in range(10)]
    assert result["log_version"] == 20


def _log(count: int) -> Log:
    log = Log()
    for index in range(count):
        log.log(type="info", content=f"row {index}")
    return log


def test_full_request_returns_only_the_tail_window(monkeypatch):
    monkeypatch.setenv("A0_LOG_WINDOW", "20")
    log = _log(60)
    out = _windowed_log_output(log, 0, 0)
    assert len(out.items) == 20
    assert out.start == 40


def test_explicit_limit_returns_that_page(monkeypatch):
    monkeypatch.setenv("A0_LOG_WINDOW", "20")
    log = _log(60)
    out = _windowed_log_output(log, 0, 5, page_from_no=10)
    assert [item["content"] for item in out.items] == [f"row {i}" for i in range(10, 15)]
    assert out.start == 10  # item space
    assert out.end == log.length  # update space: becomes log_version


def test_window_is_item_space_even_when_items_update_many_times(monkeypatch):
    """Updates far outnumber items during streaming; the window must use items."""
    monkeypatch.setenv("A0_LOG_WINDOW", "5")
    log = _log(20)
    for _ in range(50):
        log.logs[-1].update(content="row 19 updated")
    out = _windowed_log_output(log, 0, 0)
    assert len(out.items) == 5
    assert out.start == 15
    assert out.end == log.length, "log_version must stay an update cursor"


def test_window_can_be_disabled(monkeypatch):
    monkeypatch.setenv("A0_LOG_WINDOW", "0")
    out = _windowed_log_output(_log(60), 0, 0)
    assert len(out.items) == 60 and out.start == 0


def test_old_items_are_trimmed_but_the_live_tail_is_verbatim(monkeypatch):
    monkeypatch.setenv("A0_LOG_WINDOW", "0")
    monkeypatch.setenv("A0_LOG_LIVE_ITEMS", "2")
    monkeypatch.setenv("A0_LOG_OLD_CHARS", "10")
    log = Log()
    for index in range(5):
        log.log(type="tool", content="x" * 100)
    out = _windowed_log_output(log, 0, 0)
    assert "Characters hidden" not in out.items[0]["content"]
    assert out.items[0]["content"] == "x" * 10
    assert out.items[-1]["content"] == "x" * 100


def test_old_response_items_survive_at_full_length_without_marker(monkeypatch):
    """A long answer older than the live tail must round-trip verbatim."""
    monkeypatch.setenv("A0_LOG_WINDOW", "0")
    monkeypatch.setenv("A0_LOG_LIVE_ITEMS", "1")
    monkeypatch.setenv("A0_LOG_OLD_CHARS", "10")
    answer = "a" * 20_000
    log = Log()
    log.log(type="response", content=answer)
    log.log(type="tool", content="x" * 100)
    log.log(type="response", content="recent answer")
    out = _windowed_log_output(log, 0, 0)
    assert out.items[0]["content"] == answer
    assert "Characters hidden" not in out.items[0]["content"]
    assert out.items[1]["content"] == "x" * 10


def test_trimming_never_mutates_the_live_log(monkeypatch):
    from helpers.log import Log

    monkeypatch.setenv("A0_LOG_WINDOW", "0")
    monkeypatch.setenv("A0_LOG_LIVE_ITEMS", "1")
    monkeypatch.setenv("A0_LOG_OLD_CHARS", "10")
    log = Log()
    for _ in range(3):
        log.log(type="tool", content="x", kvps={"tool_args": "A" * 200})

    _windowed_log_output(log, 0, 0)

    assert len(log.logs[0].kvps["tool_args"]) == 200, "live kvps must stay intact"


def test_stale_cursor_past_the_update_space_returns_a_full_window(monkeypatch):
    """A client cursor from another update space (daemon restart, log reset) sits
    past `len(updates)`; the incremental branch would return an empty window
    forever and the chat only recovered after a reload."""
    monkeypatch.setenv("A0_LOG_WINDOW", "50")
    log = _log(6)
    stale = log.length + 700

    out = _windowed_log_output(log, stale, 0)

    assert len(out.items) == 6
    assert out.start == 0
    assert out.end == log.length


def test_incremental_poll_ships_only_touched_rows(monkeypatch):
    """`updates` is a sparse list of row indices. Serialising the contiguous
    span `first..last` shipped every untouched row in between: one update to
    row 5 plus one to row 90 returned 86 rows for 2 changes."""
    monkeypatch.setenv("A0_LOG_WINDOW", "60")
    log = _log(100)
    cursor = log.length
    log.logs[5].update(content="row 5 changed")
    log.logs[90].update(content="row 90 changed")

    out = _windowed_log_output(log, cursor, 0)

    assert [item["content"] for item in out.items] == ["row 5 changed", "row 90 changed"]
    assert out.start == 5, "start stays an item-space offset for older paging"
    assert out.end == log.length, "log_version must stay an update cursor"


def test_incremental_poll_caps_a_dense_backlog_at_the_window(monkeypatch):
    """More distinct rows changed than the window holds.

    Ship the OLDEST `A0_LOG_WINDOW` of them and advance the cursor past exactly
    those, so the next poll delivers the rest. Keeping the newest instead (the
    old behaviour) dropped the head of the backlog: with `end=log.length` the
    cursor skipped rows it never sent, and they were unreachable.
    """
    monkeypatch.setenv("A0_LOG_WINDOW", "3")
    log = _log(50)
    cursor = log.length
    for row in (10, 20, 30, 40, 45):
        log.logs[row].update(content=f"row {row} changed")

    out = _windowed_log_output(log, cursor, 0)

    assert [item["content"] for item in out.items] == [
        "row 10 changed",
        "row 20 changed",
        "row 30 changed",
    ], "the oldest three touched rows ship first, so nothing is skipped"
    assert out.end == cursor + 3, "the cursor advances only past what was sent"

    # The remainder is reachable by continuing from the returned cursor.
    rest = _windowed_log_output(log, out.end, 0)
    assert [item["content"] for item in rest.items] == [
        "row 40 changed",
        "row 45 changed",
    ]


def test_limited_poll_ships_only_touched_rows(monkeypatch):
    """The `log_limit` branch without `log_page_from` asked for N updates but
    serialised every row between the ones those updates touched."""
    monkeypatch.setenv("A0_LOG_WINDOW", "60")
    log = _log(100)
    cursor = log.length
    log.logs[5].update(content="row 5 changed")
    log.logs[90].update(content="row 90 changed")

    out = _windowed_log_output(log, cursor, 2)

    assert [item["content"] for item in out.items] == ["row 5 changed", "row 90 changed"]
    assert out.start == 5, "two updates must not ship the 86 rows between them"
    assert out.end == log.length


def test_limited_poll_ships_newest_updates_and_advances_by_what_it_sent():
    """A limited poll must not skip the deltas it did not send.

    The branch scanned `updates[start:start+limit]` (the OLDEST pending) and
    returned `end=version`, so every update between `start+limit` and the end was
    lost -- silent row loss for the shipped client, which sends `log_limit: 6`.
    """
    import threading
    from unittest.mock import MagicMock

    from helpers import state_snapshot as ss

    log = MagicMock()
    log._lock = threading.RLock()
    rows = []
    for i in range(20):
        row = MagicMock()
        row.no = i
        row.output = lambda i=i: {"no": i, "type": "info", "content": f"row{i}"}
        rows.append(row)
    log.logs = rows
    log.updates = list(range(20))

    first = ss._windowed_log_output(log, from_no=0, limit=6)
    nos = [i["no"] for i in first.items]

    assert 19 in nos, "a limited poll must include the newest rows, not the oldest"
    # Shipping the newest rows means the cursor is CURRENT; reporting 6 would
    # move `log_from` backwards against `version`, which the client treats as
    # stale, and the skipped middle is reachable only via `log_page_from`.
    assert first.end == 20, "a no-cursor poll must report the current version"

    # A real cursor advances FORWARD and keeps the unconsumed tail for next time.
    second = ss._windowed_log_output(log, from_no=6, limit=6)
    assert second.end == 12
    assert [i["no"] for i in second.items] != nos, "the next poll must move on"
    third = ss._windowed_log_output(log, from_no=12, limit=6)
    assert third.end == 18


def test_incremental_poll_delivers_a_backlog_without_skipping_rows():
    """A backlog larger than the window must be delivered across polls.

    `serialize_selected` keeps the NEWEST rows, so a 400-update backlog from
    cursor 10 shipped rows 250..399 and advanced the cursor past 10..249 -- those
    rows were unreachable, not merely paged away. Incremental callers read deltas
    in order, so the branch ships oldest-first.
    """
    import threading
    from unittest.mock import MagicMock

    from helpers import state_snapshot as ss

    log = MagicMock()
    log._lock = threading.RLock()
    rows = []
    total = 400
    for i in range(total):
        row = MagicMock()
        row.no = i
        row.output = lambda i=i: {"no": i, "type": "info", "content": f"row{i}"}
        rows.append(row)
    log.logs = rows
    log.updates = list(range(total))

    seen: set[int] = set()
    cursor = 10
    for _ in range(10):
        out = ss._windowed_log_output(log, from_no=cursor, limit=0)
        seen |= {i["no"] for i in out.items}
        if out.end <= cursor:
            break
        cursor = out.end

    assert seen == set(range(10, total)), "every pending row must be delivered"


def _repeated_update_log():
    """Rows X,A,B with update events [X, A, A, B]; row id == list index."""
    import threading
    from unittest.mock import MagicMock

    rows = []
    for index, name in enumerate(("X", "A", "B")):
        row = MagicMock()
        row.no = index
        row.output = lambda index=index, name=name: {
            "no": index,
            "type": "info",
            "content": name,
        }
        rows.append(row)
    log = MagicMock()
    log._lock = threading.RLock()
    log.logs = rows
    log.updates = [0, 1, 1, 2]
    return log


def test_incremental_poll_advances_by_raw_updates_not_distinct_rows(monkeypatch):
    """`[X,A,A,B]` from cursor 1 must ship A and B once, then nothing.

    Advancing by the distinct count (2) set the cursor to 3, so the next poll
    re-sent B (the event at raw position 3) before reaching the end.
    """
    monkeypatch.setenv("A0_LOG_WINDOW", "50")
    from helpers import state_snapshot as ss

    log = _repeated_update_log()

    first = ss._windowed_log_output(log, from_no=1, limit=0)
    assert [item["content"] for item in first.items] == ["A", "B"]
    assert first.end == 4, "the cursor must pass every raw event it consumed"

    rest = ss._windowed_log_output(log, from_no=first.end, limit=0)
    assert rest.items == []
    assert rest.end == 4


def test_incremental_poll_duplicate_run_boundary_ships_next_row_once(monkeypatch):
    """Window 1 with `[X,A,A,B]` from cursor 1: ship A, consume both A events."""
    monkeypatch.setenv("A0_LOG_WINDOW", "1")
    from helpers import state_snapshot as ss

    log = _repeated_update_log()

    first = ss._windowed_log_output(log, from_no=1, limit=0)
    assert [item["content"] for item in first.items] == ["A"]
    assert first.end == 3, "trailing repeats of the shipped row are consumed too"

    rest = ss._windowed_log_output(log, from_no=first.end, limit=0)
    assert [item["content"] for item in rest.items] == ["B"]
    assert rest.end == 4


def test_limited_poll_consumes_repeated_update_run(monkeypatch):
    """A limited poll over `[X,A,A,B]` from cursor 1 must not replay A."""
    monkeypatch.setenv("A0_LOG_WINDOW", "50")
    from helpers import state_snapshot as ss

    log = _repeated_update_log()

    first = ss._windowed_log_output(log, from_no=1, limit=2)
    assert [item["content"] for item in first.items] == ["A"]
    assert first.end == 3

    rest = ss._windowed_log_output(log, from_no=first.end, limit=2)
    assert [item["content"] for item in rest.items] == ["B"]
    assert rest.end == 4

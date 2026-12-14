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


def _turn_log():
    log = Log()
    user = log.log(type="user", content="hello")
    for index in range(5):
        log.log(type="tool", content=f"step {index}")
    log.log(
        type="response",
        content="answer",
        agentno=0,
        kvps={"response_completed_at": 999.0},
    )
    return log, user


def test_last_turn_summary_counts_whole_turn_and_uses_completion_time():
    from helpers import state_snapshot as snapshot

    log, user = _turn_log()
    items = list(log.logs)
    updates = list(log.updates)
    index = snapshot._find_last_user_index(items)

    summary = snapshot._last_turn_summary(log, items, log.guid, len(updates), False, index)
    assert summary["steps"] == 5
    assert summary["start"] == user.timestamp
    assert summary["end"] == 999.0
    assert summary["state"] == "completed"
    assert summary["warning_steps"] == 0
    assert summary["info_steps"] == 0
    assert summary["last"] == items[-1].timestamp
    assert summary["key"] == "no:0", "an id-less user row falls back to its item number"

    running = snapshot._last_turn_summary(log, items, log.guid, len(updates), True, index)
    assert running["state"] == "running"
    assert running["end"] is None


def test_mid_commentary_finished_is_not_completion_and_stop_marker_wins():
    from helpers import state_snapshot as snapshot

    log = Log()
    log.log(type="user", content="hello")
    log.log(type="response", content="commentary", agentno=0, kvps={"finished": True})
    items = list(log.logs)
    index = snapshot._find_last_user_index(items)
    summary = snapshot._last_turn_summary(log, items, log.guid, len(log.updates), False, index)
    assert summary["state"] == "ended", "mid-commentary finished must not complete the turn"

    log.log(type="info", content="Agent process stopped.", finished=True)
    items = list(log.logs)
    summary = snapshot._last_turn_summary(log, items, log.guid, len(log.updates), True, index)
    assert summary["state"] == "stopped", "the stop marker wins even while turn_active is true"
    assert summary["end"] == items[-1].timestamp
    assert summary["info_steps"] == 0, "the terminal stop row is a marker, not a counted step"


def test_stopped_turn_metadata_on_the_user_row_is_authoritative():
    from helpers import state_snapshot as snapshot

    log = Log()
    log.log(type="user", content="hello", kvps={"turn_stopped_at": 123.0})
    log.log(type="agent", content="working")
    items = list(log.logs)
    index = snapshot._find_last_user_index(items)
    summary = snapshot._last_turn_summary(log, items, log.guid, len(log.updates), True, index)
    assert summary["state"] == "stopped"
    assert summary["end"] == 123.0


def test_turn_summary_attaches_to_user_rows_and_to_one_delta_row(monkeypatch):
    from helpers import state_snapshot as snapshot

    monkeypatch.setenv("A0_LOG_WINDOW", "3")
    log, user = _turn_log()
    items = list(log.logs)
    updates = list(log.updates)
    index = snapshot._find_last_user_index(items)
    summary = snapshot._last_turn_summary(log, items, log.guid, len(updates), False, index)

    window = snapshot._windowed_log_output(
        log, 0, 0, captured=(items, updates, log.guid)
    )
    assert len(window.items) == 3
    assert all(row["type"] != "user" for row in window.items)
    snapshot._attach_turn_summaries(
        log, items, window.items, log.guid, len(updates), False, index, summary
    )
    carriers = [row for row in window.items if "turn_summary" in row]
    assert len(carriers) == 1, "the active summary rides one shipped row, not every row"
    assert carriers[0]["turn_summary"]["steps"] == 5

    page = snapshot._windowed_log_output(
        log, 0, 1, page_from_no=0, captured=(items, updates, log.guid)
    )
    snapshot._attach_turn_summaries(
        log, items, page.items, log.guid, len(updates), False, index, summary
    )
    assert page.items[0]["type"] == "user"
    assert page.items[0]["kvps"]["turn_summary"]["steps"] == 5
    assert "turn_summary" not in page.items[0], "user rows use kvps, never a duplicate top-level copy"


@pytest.mark.asyncio
async def test_liveness_only_push_carries_the_fresh_whole_turn_summary(monkeypatch):
    from dataclasses import replace

    from helpers import state_snapshot as snapshot

    monkeypatch.setenv("A0_LOG_WINDOW", "3")
    log, _user = _turn_log()
    ctx = SimpleNamespace(id="synthetic-turn-summary", log=log, paused=False, _turn_state="active")

    class Notifications:
        def output_with_state(self, start=0):
            return [], "notifications", 0

    monkeypatch.setattr(snapshot.AgentContext, "get", staticmethod(lambda _: ctx))
    monkeypatch.setattr(
        snapshot.AgentContext,
        "get_notification_manager",
        staticmethod(lambda: Notifications()),
    )
    monkeypatch.setattr(snapshot.TaskScheduler, "get", staticmethod(lambda: object()))
    # Target the summary delivery path, not whichever turn-active detector this
    # tree carries (HEAD and the shared working tree intentionally differ here).
    turn_state = {"active": True}
    monkeypatch.setattr(snapshot, "_context_turn_active", lambda _ctx: turn_state["active"])
    request = snapshot.StateRequestV1(
        context=ctx.id,
        log_from=0,
        notifications_from=0,
        timezone="UTC",
    )

    first = await snapshot.build_snapshot_from_request(request=request, include_collections=False)
    assert first["turn_active"] is True
    assert len(first["logs"]) == 3
    assert first["log_turn_summary"]["state"] == "running"
    assert first["log_turn_summary"]["steps"] == 5
    assert any("turn_summary" in row for row in first["logs"])

    turn_state["active"] = False
    second = await snapshot.build_snapshot_from_request(
        request=replace(request, log_from=first["log_version"]),
        include_collections=False,
    )
    assert second["logs"] == [], "liveness-only push ships no rows"
    assert second["log_version"] == first["log_version"], "the cursor does not advance"
    assert second["turn_active"] is False
    assert second["log_turn_summary"]["state"] == "completed"
    assert second["log_turn_summary"]["end"] == 999.0


def test_summary_counts_stop_at_the_true_final_answer():
    from helpers import state_snapshot as snapshot

    log = Log()
    log.log(type="user", content="hello")
    log.log(type="tool", content="real step")
    log.log(type="response", content="answer", agentno=0,
            kvps={"response_completed_at": 999.0})
    log.log(type="warning", content="late warning")
    log.log(type="tool", content="late tool result")
    log.log(type="info", content="late bookkeeping")
    items = list(log.logs)
    index = snapshot._find_last_user_index(items)
    summary = snapshot._last_turn_summary(
        log, items, log.guid, len(log.updates), False, index
    )
    assert summary["steps"] == 1, "only the step before the final counts"
    assert summary["warning_steps"] == 0, "post-final warnings do not inflate the turn"
    assert summary["info_steps"] == 0, "post-final bookkeeping does not inflate the turn"
    assert summary["state"] == "completed"
    assert summary["end"] == 999.0


def test_finished_only_historical_turn_is_ended_honestly():
    from helpers import state_snapshot as snapshot

    log = Log()
    log.log(type="user", content="hello")
    log.log(type="agent", content="generation")
    response = log.log(type="response", content="legacy answer", agentno=0,
                       kvps={"finished": True})
    log.log(type="user", content="next turn")
    items = list(log.logs)
    summary = snapshot._summarize_turn(
        items, 0, turn_active=False, is_last_turn=False, version=len(log.updates)
    )
    assert summary["state"] == "ended", "finished alone is not a sound completion marker"
    assert summary["end"] == response.timestamp

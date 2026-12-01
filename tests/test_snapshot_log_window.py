import os

from helpers.log import Log
from helpers.state_snapshot import _log_window_size, _trim_old_items, _windowed_log_output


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
    assert "Characters hidden" in out.items[0]["content"]
    assert len(out.items[0]["content"]) < 100
    assert out.items[-1]["content"] == "x" * 100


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

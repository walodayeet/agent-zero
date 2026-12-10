"""The turn-journal isolation fixture must actually isolate.

`turn_journal.append` returns early when the chat folder is missing (the guard
that stops a deleted chat from being resurrected). A fixture that only patches
`_path` therefore drops every write, and any heal test built on it asserts
against an empty journal — a false green that looks like passing coverage.
This pins the round-trip AND that the real `usr/chats` tree is never touched.
"""

import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from helpers import files
from helpers import turn_journal


def test_append_round_trips_inside_the_fixture():
    """A start/end pair must land and flip incomplete() — proving writes are kept."""
    assert turn_journal.last_event("fixture-probe") is None

    turn_journal.append("fixture-probe", "turn_start")
    assert turn_journal.last_event("fixture-probe") is not None, (
        "the isolation fixture dropped the write: it patched _path without "
        "creating the parent directory, so append() no-opped"
    )
    assert turn_journal.incomplete("fixture-probe") is True

    turn_journal.append("fixture-probe", "turn_end", status="ok")
    assert turn_journal.incomplete("fixture-probe") is False


def test_fixture_writes_outside_the_live_chat_tree():
    """No journal file may appear under the real usr/chats for a synthetic id."""
    live_dir = files.get_abs_path("usr", "chats", "fixture-probe")
    assert not os.path.exists(live_dir), (
        f"isolation leaked into the live tree: {live_dir}"
    )
    turn_journal.append("fixture-probe", "turn_start")
    assert not os.path.exists(live_dir), (
        f"turn_journal wrote into the live usr/chats tree: {live_dir}"
    )

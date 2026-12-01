"""Chat ordering must sort by instant, not by ISO text.

`Context.output()` serializes `created_at` with the USER's offset at creation time.
Chats created under a different timezone keep that offset, and real data mixes them
(276 chats at +00:00, 15 at +07:00). A plain string sort compares wall-clock text
and gets the order wrong; `sorted(...)` on the parsed instant is correct.
"""

from datetime import datetime

import pytest

from helpers import persist_chat


def _sort_key(row: dict) -> float:
    """Mirror of the key used by state_snapshot and the connector."""
    value = row.get("created_at")
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def test_lexical_order_disagrees_with_real_order():
    later_utc = {"id": "b", "created_at": "2026-11-08T07:00:00+00:00"}
    earlier_plus7 = {"id": "a", "created_at": "2026-11-08T13:00:52+07:00"}
    rows = [later_utc, earlier_plus7]

    # The bug: a string sort puts the +07:00 row first because "13:00" > "07:00".
    assert sorted(rows, key=lambda r: r["created_at"], reverse=True)[0]["id"] == "a"
    # The fix: parsed instants order them correctly.
    assert sorted(rows, key=_sort_key, reverse=True)[0]["id"] == "b"


def test_sort_key_tolerates_numbers_and_missing_values():
    assert _sort_key({"created_at": 1762600000}) == 1762600000.0
    assert _sort_key({"created_at": None}) == 0.0
    assert _sort_key({}) == 0.0
    assert _sort_key({"created_at": "not-a-date"}) == 0.0


@pytest.mark.parametrize(
    "module_path",
    [
        "helpers/state_snapshot.py",
        "plugins/_a0_connector/api/v1/chats_list.py",
    ],
)
def test_sources_sort_on_a_parsed_instant(module_path):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    source = (root / module_path).read_text(encoding="utf-8")
    assert "fromisoformat" in source, module_path
    # The raw string key must be gone.
    assert 'key=lambda c: c.get("created_at") or ""' not in source, module_path
    assert 'key=lambda x: x["created_at"]' not in source, module_path

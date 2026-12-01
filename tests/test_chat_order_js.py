"""Sidebar ordering rules: new chats on top, arranged chats keep their order."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MODULE = PROJECT_ROOT / "usr" / "plugins" / "a0_chat_actions" / "webui" / "chat-order.js"


def _run(script: str) -> dict:
    source = MODULE.read_text(encoding="utf-8")
    node_script = (
        "const { sortChatsWithOrder, recencyOf } = await import('data:text/javascript,' + "
        f"encodeURIComponent({json.dumps(source)}));\n"
        + script
    )
    out = subprocess.run(
        ["node", "--input-type=module"],
        input=node_script,
        capture_output=True,
        text=True,
        timeout=20,
        cwd=str(PROJECT_ROOT),
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is required")
def test_new_chats_sort_above_arranged_ones():
    result = _run(
        """
const rows = [
  {id: 'arranged-1', last_message: '2026-01-01T00:00:00Z'},
  {id: 'new-old', last_message: '2026-03-01T00:00:00Z'},
  {id: 'arranged-2', last_message: '2026-02-01T00:00:00Z'},
  {id: 'new-newest', last_message: '2026-04-01T00:00:00Z'},
];
const rank = new Map([['arranged-1', 0], ['arranged-2', 1]]);
console.log(JSON.stringify(sortChatsWithOrder(rows, rank).map((row) => row.id)));
"""
    )
    # New chats first (newest first), then the arranged order untouched.
    assert result == ["new-newest", "new-old", "arranged-1", "arranged-2"]


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is required")
def test_pinned_rows_stay_first_and_empty_rank_is_a_noop():
    result = _run(
        """
const rows = [{id: 'a'}, {id: 'pin'}, {id: 'b'}];
const rank = new Map([['a', 1], ['pin', 5], ['b', 2]]);
const pinned = sortChatsWithOrder(rows, rank, (row) => row.id === 'pin').map((row) => row.id);
const plain = sortChatsWithOrder(rows, new Map()).map((row) => row.id);
console.log(JSON.stringify({ pinned, plain }));
"""
    )
    assert result["pinned"] == ["pin", "a", "b"]
    assert result["plain"] == ["a", "pin", "b"]

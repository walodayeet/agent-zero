"""Numeric subtraction of ISO timestamps yields NaN and silently disables sorts.

`Context.output()` serializes `created_at` with `Localization.serialize_datetime`,
i.e. an ISO-8601 **string**, so every `(b.created_at || 0) - (a.created_at || 0)`
comparator in the WebUI was a no-op.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
HELPER = PROJECT_ROOT / "webui" / "js" / "time-parse.js"


def _run_node(source: str) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required.")
    result = subprocess.run(
        [node, "--input-type=module", "-e", source],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_iso_timestamps_sort_newest_first():
    out = _run_node(
        f"""
        const {{ compareNewestFirst, timeToMs }} = await import({json.dumps(HELPER.as_uri())});
        const rows = [
          {{ id: "old", created_at: "2026-11-08T10:00:00+00:00" }},
          {{ id: "new", created_at: "2026-11-08T13:00:00+00:00" }},
          {{ id: "mid", created_at: "2026-11-08T11:00:00+00:00" }},
        ];
        const sorted = [...rows].sort(compareNewestFirst).map(r => r.id);
        // The buggy comparator produced the input order (NaN compares as equal).
        if (sorted.join(",") !== "new,mid,old") {{
          throw new Error(`iso sort wrong: ${{sorted.join(",")}}`);
        }}
        // unix-seconds floats (log `timestamp`) and plain numbers must agree.
        if (timeToMs("1762600000.5") !== 1762600000500) throw new Error("seconds");
        if (timeToMs(1762600000500) !== 1762600000500) throw new Error("millis");
        if (timeToMs(undefined) !== 0) throw new Error("missing");
        console.log("ok");
        """
    )
    assert out == "ok"


def test_webui_sorts_use_the_shared_comparator():
    for relative in (
        "webui/components/sidebar/chats/chats-store.js",
        "plugins/_scheduler/webui/sidebar/tasks-store.js",
    ):
        source = (PROJECT_ROOT / relative).read_text(encoding="utf-8")
        assert "compareNewestFirst" in source, relative
        # The raw subtraction must be gone: it is a silent no-op on ISO strings.
        assert "(b.created_at || 0) - (a.created_at || 0)" not in source, relative
        assert "(b?.created_at || 0) - (a?.created_at || 0)" not in source, relative

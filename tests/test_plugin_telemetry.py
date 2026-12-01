"""Plugin extension telemetry: recording, rotation, sliding-window summary."""
import json
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import files, plugin_telemetry as telemetry


@pytest.fixture()
def metrics(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    monkeypatch.delenv("A0_PLUGIN_TELEMETRY", raising=False)
    monkeypatch.delenv("A0_PLUGIN_TELEMETRY_FILE", raising=False)
    return tmp_path / "usr" / "metrics" / "plugins.jsonl"


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _write_rows(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def _row(plugin, point="message_loop_prompts", duration=0.1, error=False, age_s=0.0):
    return {
        "ts": time.time() - age_s,
        "plugin": plugin,
        "point": point,
        "duration_s": duration,
        "error": error,
        "context_id": "ctx",
    }


def test_disabled_writes_nothing(metrics, monkeypatch):
    monkeypatch.setenv("A0_PLUGIN_TELEMETRY", "0")
    telemetry.record("demo", "monologue_start", 0.01)
    assert not metrics.exists()


def test_enabled_writes_one_line_per_call(metrics):
    telemetry.record("demo", "monologue_start", 0.0123, error=True, context_id="abc")
    telemetry.record("other", "monologue_end", 0.5)
    telemetry.flush()
    rows = _rows(metrics)
    assert len(rows) == 2
    assert rows[0]["plugin"] == "demo"
    assert rows[0]["point"] == "monologue_start"
    assert rows[0]["error"] is True
    assert rows[0]["context_id"] == "abc"
    assert rows[0]["duration_s"] == pytest.approx(0.0123)
    assert isinstance(rows[0]["ts"], float)


def test_record_rotates_at_limit(metrics, monkeypatch):
    monkeypatch.setattr(telemetry, "MAX_BYTES", 200)
    for _ in range(20):
        telemetry.record("demo", "point", 0.001)
    telemetry.flush()
    rotated = metrics.with_suffix(metrics.suffix + ".1")
    assert rotated.exists()
    assert len(_rows(rotated)) + len(_rows(metrics)) <= 20
    assert metrics.exists()


def test_record_caps_line_size(metrics):
    telemetry.record("p" * 5000, "x" * 5000, 0.1, context_id="c" * 5000)
    telemetry.flush()
    lines = metrics.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert len(lines[0]) <= telemetry.MAX_LINE_CHARS


def test_summary_aggregates_calls_errors_percentiles(metrics):
    _write_rows(
        metrics,
        [
            _row("alpha", "p1", 0.1),
            _row("alpha", "p1", 0.2),
            _row("alpha", "p2", 0.3, error=True),
            _row("beta", "p1", 1.0, error=True),
        ],
    )
    data = telemetry.summary(24)
    assert data["window_hours"] == 24
    alpha = data["plugins"]["alpha"]
    assert alpha["calls"] == 3
    assert alpha["errors"] == 1
    assert alpha["total_s"] == pytest.approx(0.6, abs=1e-6)
    assert alpha["max_s"] == pytest.approx(0.3, abs=1e-6)
    # sorted durations [0.1, 0.2, 0.3]: ceil(50%*3)-1 = 1 -> 0.2 ; p90 -> 0.3
    assert alpha["p50_s"] == pytest.approx(0.2, abs=1e-6)
    assert alpha["p90_s"] == pytest.approx(0.3, abs=1e-6)
    assert alpha["p95_s"] == pytest.approx(0.3, abs=1e-6)
    assert alpha["top_points"][0][0] == "p1"
    assert alpha["top_points"][0][1] == 2
    assert alpha["top_points"][0][2] == pytest.approx(0.3, abs=1e-6)
    assert data["plugins"]["beta"]["errors"] == 1
    assert data["plugins"]["beta"]["calls"] == 1


def test_summary_filters_outside_window(metrics):
    _write_rows(
        metrics,
        [
            _row("fresh", "p", 0.1, age_s=60),
            _row("stale", "p", 5.0, age_s=3 * 3600),
        ],
    )
    data = telemetry.summary(1)
    assert set(data["plugins"]) == {"fresh"}
    assert data["plugins"]["fresh"]["calls"] == 1


def test_summary_ignores_bad_lines(metrics):
    metrics.parent.mkdir(parents=True, exist_ok=True)
    good = json.dumps(_row("alpha", "p", 0.2))
    metrics.write_text(
        "not json\n"
        + good
        + "\n[1,2,3]\n"
        + '{"ts": "nope", "plugin": "x", "duration_s": 1}\n'
        + '{"ts": ' + str(time.time()) + ', "plugin": "", "duration_s": 1}\n'
        + '{"truncated": ',
        encoding="utf-8",
    )
    data = telemetry.summary(24)
    assert set(data["plugins"]) == {"alpha"}
    assert data["plugins"]["alpha"]["calls"] == 1


def test_summary_missing_file_is_empty(metrics):
    data = telemetry.summary(24)
    assert data == {"window_hours": 24, "plugins": {}}


def test_summary_caps_stored_durations(metrics, monkeypatch):
    monkeypatch.setattr(telemetry, "MAX_DURATIONS", 3)
    _write_rows(metrics, [_row("alpha", "p", 0.001 * i) for i in range(1, 11)])
    stats = telemetry.summary(24)["plugins"]["alpha"]
    assert stats["calls"] == 10
    assert stats["max_s"] == pytest.approx(0.01, abs=1e-9)
    # Only the first 3 samples feed percentiles.
    assert stats["p50_s"] == pytest.approx(0.002, abs=1e-9)
    assert stats["p95_s"] == pytest.approx(0.003, abs=1e-9)


def test_report_text_lists_plugins_ordered_by_total(metrics):
    _write_rows(
        metrics,
        [
            _row("slow", "p", 2.0),
            _row("slow", "p", 3.0),
            _row("fast", "p", 0.1),
        ],
    )
    text = telemetry.report_text(24)
    assert "slow" in text and "fast" in text
    assert text.index("slow") < text.index("fast")
    assert "Plugin extension cost" in text


def test_report_text_empty(metrics):
    assert "(no plugin telemetry)" in telemetry.report_text(24)


def test_fail_open_on_unwritable_path(metrics, monkeypatch):
    monkeypatch.setenv("A0_PLUGIN_TELEMETRY_FILE", "/proc/definitely/not/here.jsonl")
    telemetry.record("demo", "p", 0.1)  # must not raise
    assert telemetry.summary(24) == {"window_hours": 24, "plugins": {}}
    assert isinstance(telemetry.report_text(24), str)


def test_summary_does_not_raise_on_garbage_file_type(metrics, monkeypatch):
    metrics.parent.mkdir(parents=True, exist_ok=True)
    metrics.write_bytes(b"\x00\xff\xfe garbage")
    data = telemetry.summary(24)
    assert data["plugins"] == {}


def test_record_buffers_until_flush(metrics):
    telemetry.record("demo", "p", 0.1)
    assert not metrics.exists()
    telemetry.flush()
    assert metrics.exists()
    assert len(_rows(metrics)) == 1

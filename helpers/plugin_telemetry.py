"""Plugin extension telemetry: per-call records, aggregation, text report.

Every extension execution is appended as one JSON line to
``usr/metrics/plugins.jsonl`` (rotated to ``.1`` at 8 MB) unless
``A0_PLUGIN_TELEMETRY=0``. Records are kept per call on purpose — the point is
per-point latency detail, not sampling — but each line's free-text fields are
capped so a runaway plugin cannot blow up the file.

:func:`summary` streams the file (tolerating torn/foreign lines) and aggregates
per plugin within a time window. Duration lists are capped at
``MAX_DURATIONS`` per plugin: percentile fields are computed from the first
5 000 samples seen in the window, while ``calls``, ``errors``, ``total_s`` and
``max_s`` still cover every row. At the expected volume (thousands of calls per
day) the cap is a safety net, not a normal path.

Everything here fails open: telemetry must never break a turn.
"""

from __future__ import annotations

import atexit
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from helpers import files

TELEMETRY_FILE = ("usr", "metrics", "plugins.jsonl")
MAX_BYTES = 8 * 1024 * 1024
MAX_LINE_CHARS = 4096
MAX_FIELD_CHARS = 200
MAX_DURATIONS = 5000

_LOCK = threading.Lock()
_BUFFER: list[str] = []
_BUFFER_LIMIT = 64
_FLUSH_INTERVAL_S = 5.0
_LAST_FLUSH = 0.0
_FLUSHER: "threading.Thread | None" = None


def _ensure_flusher() -> None:
    global _FLUSHER
    if _FLUSHER is not None and _FLUSHER.is_alive():
        return

    def _loop() -> None:
        while True:
            time.sleep(_FLUSH_INTERVAL_S)
            try:
                flush()
            except Exception:
                pass

    _FLUSHER = threading.Thread(target=_loop, name="a0-plugin-telemetry", daemon=True)
    _FLUSHER.start()


def flush() -> None:
    """Write buffered rows with one append (timer, summary reads, process exit)."""
    global _LAST_FLUSH
    with _LOCK:
        if not _BUFFER:
            _LAST_FLUSH = time.time()
            return
        rows = list(_BUFFER)
        _BUFFER.clear()
    try:
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Append in small batches so rotation still triggers inside one flush.
        for start in range(0, len(rows), 16):
            _rotate(path)
            with path.open("a", encoding="utf-8") as handle:
                handle.write("\n".join(rows[start:start + 16]) + "\n")
    except Exception:
        pass
    _LAST_FLUSH = time.time()


atexit.register(lambda: flush())


def enabled() -> bool:
    return os.environ.get("A0_PLUGIN_TELEMETRY", "1") != "0"


def _path() -> Path:
    override = os.environ.get("A0_PLUGIN_TELEMETRY_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(files.get_abs_path(*TELEMETRY_FILE))


def _clip(value: Any, limit: int = MAX_FIELD_CHARS) -> str:
    text = str(value or "")
    return text[:limit]


def _rotate(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size >= MAX_BYTES:
            rotated = path.with_suffix(path.suffix + ".1")
            try:
                rotated.unlink()
            except FileNotFoundError:
                pass
            path.rename(rotated)
    except Exception:
        pass


def record(
    plugin: str,
    extension_point: str,
    duration_s: float,
    error: bool = False,
    context_id: str = "",
) -> None:
    """Append one extension execution record. Never raises."""
    if not enabled():
        return
    try:
        try:
            duration = max(0.0, float(duration_s))
        except (TypeError, ValueError):
            duration = 0.0
        row = {
            "ts": round(time.time(), 3),
            "plugin": _clip(plugin),
            "point": _clip(extension_point),
            "duration_s": round(duration, 6),
            "error": bool(error),
            "context_id": _clip(context_id),
        }
        line = json.dumps(row, separators=(",", ":"), ensure_ascii=False)
        if len(line) > MAX_LINE_CHARS:
            row["plugin"] = _clip(plugin, 64)
            row["point"] = _clip(extension_point, 64)
            row["context_id"] = ""
            line = json.dumps(row, separators=(",", ":"), ensure_ascii=False)
            if len(line) > MAX_LINE_CHARS:
                line = line[:MAX_LINE_CHARS]
        with _LOCK:
            _BUFFER.append(line)
            should_flush = len(_BUFFER) >= _BUFFER_LIMIT or (
                time.time() - _LAST_FLUSH >= _FLUSH_INTERVAL_S
            )
        _ensure_flusher()
        if should_flush:
            flush()
    except Exception:
        # Telemetry must never break a turn.
        pass


def _iter_rows(cutoff: float):
    try:
        path = _path()
        if not path.exists():
            return
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(row, dict):
                    continue
                try:
                    ts = float(row.get("ts"))
                    duration = float(row.get("duration_s"))
                except (TypeError, ValueError):
                    continue
                if ts < cutoff:
                    continue
                plugin = str(row.get("plugin") or "")
                if not plugin:
                    continue
                yield plugin, str(row.get("point") or ""), duration, bool(row.get("error"))
    except Exception:
        return


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(sorted_values[0], 6)
    rank = int(-(-len(sorted_values) * pct // 100)) - 1  # ceil(pct/100 * n) - 1
    rank = max(0, min(rank, len(sorted_values) - 1))
    return round(sorted_values[rank], 6)


def summary(window_hours: float = 24.0) -> dict:
    try:
        flush()
    except Exception:
        pass
    """Aggregate per-plugin extension cost over the last ``window_hours``."""
    try:
        window = max(0.0, float(window_hours))
    except (TypeError, ValueError):
        window = 24.0
    try:
        cutoff = time.time() - window * 3600.0
        buckets: dict[str, dict[str, Any]] = {}
        for plugin, point, duration, error in _iter_rows(cutoff):
            bucket = buckets.get(plugin)
            if bucket is None:
                bucket = {
                    "calls": 0,
                    "errors": 0,
                    "total_s": 0.0,
                    "max_s": 0.0,
                    "durations": [],
                    "points": {},
                }
                buckets[plugin] = bucket
            bucket["calls"] += 1
            bucket["errors"] += 1 if error else 0
            bucket["total_s"] += duration
            if duration > bucket["max_s"]:
                bucket["max_s"] = duration
            if len(bucket["durations"]) < MAX_DURATIONS:
                bucket["durations"].append(duration)
            point_stats = bucket["points"].get(point)
            if point_stats is None:
                point_stats = [0, 0.0]
                bucket["points"][point] = point_stats
            point_stats[0] += 1
            point_stats[1] += duration

        plugins: dict[str, dict[str, Any]] = {}
        for plugin, bucket in buckets.items():
            durations = sorted(bucket["durations"])
            top_points = sorted(
                (
                    [point, calls, round(total, 6)]
                    for point, (calls, total) in bucket["points"].items()
                ),
                key=lambda item: item[2],
                reverse=True,
            )
            plugins[plugin] = {
                "calls": bucket["calls"],
                "errors": bucket["errors"],
                "total_s": round(bucket["total_s"], 6),
                "p50_s": _percentile(durations, 50),
                "p90_s": _percentile(durations, 90),
                "p95_s": _percentile(durations, 95),
                "max_s": round(bucket["max_s"], 6),
                "top_points": top_points,
            }
        return {"window_hours": window, "plugins": plugins}
    except Exception:
        return {"window_hours": window, "plugins": {}}


def report_text(window_hours: float = 24.0, limit: int = 15) -> str:
    try:
        flush()
    except Exception:
        pass
    """Compact human table of the busiest plugins by total extension time."""
    try:
        data = summary(window_hours)
        window = data.get("window_hours", window_hours)
        rows = sorted(
            data.get("plugins", {}).items(),
            key=lambda item: item[1].get("total_s", 0.0),
            reverse=True,
        )
        header = (
            f"Plugin extension cost, last {window:g}h "
            f"(top {min(limit, len(rows))} of {len(rows)})"
        )
        if not rows:
            return header + "\n(no plugin telemetry)"
        lines = [
            header,
            f"{'plugin':<28} {'calls':>7} {'err':>5} {'total_s':>9} "
            f"{'p50_ms':>8} {'p95_ms':>8} {'max_ms':>8}",
        ]
        for plugin, stats in rows[:limit]:
            lines.append(
                f"{plugin[:28]:<28} {stats['calls']:>7} {stats['errors']:>5} "
                f"{stats['total_s']:>9.3f} "
                f"{stats['p50_s'] * 1000:>8.2f} "
                f"{stats['p95_s'] * 1000:>8.2f} "
                f"{stats['max_s'] * 1000:>8.2f}"
            )
        return "\n".join(lines)
    except Exception:
        return "plugin telemetry unavailable"

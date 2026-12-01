"""Per-turn timing metrics with no effect on agent behaviour.

Records one JSON object per user turn in ``usr/metrics/turns.jsonl`` unless
``A0_TURN_METRICS=0``. Model/tool spans are collected in memory and flushed at
turn end so a busy loop never performs synchronous disk I/O per token.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from helpers import files


class TurnMetrics:
    def __init__(self, context_id: str, model: str = "") -> None:
        self.context_id = context_id
        self.model = model
        self.started = time.time()
        self._t0 = time.perf_counter()
        self.events: list[dict[str, Any]] = []
        self._ended = False

    @property
    def enabled(self) -> bool:
        return os.environ.get("A0_TURN_METRICS", "1") != "0"

    def api(
        self,
        duration: float,
        *,
        error: bool = False,
        iteration: int | None = None,
        usage: dict | None = None,
        first_chunk_s: float | None = None,
    ) -> None:
        if self.enabled:
            event = {
                "kind": "api",
                "duration_s": round(duration, 4),
                "error": error,
                **({"iteration": iteration} if iteration is not None else {}),
                **({"usage": usage} if isinstance(usage, dict) and usage else {}),
                **({"first_chunk_s": round(first_chunk_s, 4)} if first_chunk_s is not None else {}),
            }
            if isinstance(usage, dict):
                prompt = usage.get("prompt_tokens")
                cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                if isinstance(prompt, int) and isinstance(cached, int):
                    event["uncached_tokens"] = max(0, prompt - cached)
                    event["cache_hit_ratio"] = round(cached / prompt, 4) if prompt else 0.0
            self.events.append(event)

    def tool(
        self,
        name: str,
        duration: float,
        *,
        error: bool = False,
        iteration: int | None = None,
    ) -> None:
        if self.enabled:
            self.events.append(
                {
                    "kind": "tool",
                    "tool": name,
                    "duration_s": round(duration, 4),
                    "error": error,
                    **({"iteration": iteration} if iteration is not None else {}),
                }
            )

    def end(self, status: str = "ok") -> None:
        if not self.enabled or self._ended:
            return
        if not str(self.context_id or "").strip():
            # Context-less agents (test fixtures, probes) would pollute the live
            # turns.jsonl with 6 ms "ok" turns and skew every latency audit.
            self._ended = True
            return
        self._ended = True
        record = {
            "ts": round(self.started, 3),
            "context": self.context_id,
            "model": self.model,
            "status": status,
            "duration_s": round(time.perf_counter() - self._t0, 4),
            "events": self.events,
        }
        try:
            path = Path(files.get_abs_path("usr", "metrics", "turns.jsonl"))
            override = os.environ.get("A0_TURN_METRICS_FILE", "").strip()
            if override:
                path = Path(override).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        except Exception:
            # Metrics must never break a turn.
            pass

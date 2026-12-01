# turn_metrics.py DOX

# Purpose

- Record one JSON line per user turn in `usr/metrics/turns.jsonl` (disable with `A0_TURN_METRICS=0`).
- Provide the latency/cache evidence used for tuning: per-call `duration_s`, `first_chunk_s`, `usage`, derived `uncached_tokens` and `cache_hit_ratio`, plus tool spans.

## Ownership

- `TurnMetrics` owns the in-memory event list, the closed/open state and the flush at turn end.
- `api(...)` records a model call; `tool(...)` records a tool span; `end(status)` writes the record.

## Contracts

- Observational only: metrics must never change agent behaviour or block a turn. Spans are buffered and flushed once at `end` so a token loop performs no per-chunk disk I/O.
- `uncached_tokens = prompt_tokens - prompt_tokens_details.cached_tokens` and `cache_hit_ratio = cached / prompt_tokens` are derived only when both fields are integers. Cache ratio is billing accounting, not latency: judge speed by `first_chunk_s` and absolute uncached tokens.
- A0's `prompt_tokens` includes cached input; other harnesses may report the uncached portion as `input`. Do not compare fields across harnesses without normalizing.
- Flush failures must be swallowed; a metrics write error cannot fail a completed turn.

## Verification

- `tests/test_turn_metrics.py`; live records visible in `usr/metrics/turns.jsonl` and per-turn `turn-journal.jsonl`.

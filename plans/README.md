# Implementation Plans

Generated from the read-only audit in `AGENT-ZERO-IMPROVEMENT-AUDIT.md`
(commit `668525c6`, 2026-10-25). Execute in order unless dependencies say
otherwise. Executors: read the full plan, honor STOP conditions, and update the
status row.

| Plan | Title | Priority | Effort | Depends on | Status |
|---|---|---|---|---|---|
| 001 | Turn budget and metrics | P1 | S | — | DONE |
| 002 | Prompt hook timeouts and structural cache | P1 | M | 001 | DONE |
| 003 | Durable turn journal | P1 | L | 001 | DONE (report-only; restart/load verified) |
| 004 | Tool runtime + parallel native tools | P2 | L | 003 | DONE (host adapter; only explicit Tool.concurrency_safe opt-ins parallelize; others serial) |
| 005 | Model roles and fallback chains | P2 | M | — | DONE |

Hermes parity matrix: `plans/006-hermes-feature-parity.md` and `plans/HERMES-PLUGIN-PORTS.md`.

Deferred candidates from the audit: memory blocks/archival provider, SQLite
chat index/append-only persistence, lazy plugin WebUI assets, interactive tool
approvals, evaluation/CI perf harness.

## Dependency notes
- 002 benefits from 001 metrics to prove the timeout/caching effect.
- 003 uses the same event vocabulary as 001; land metrics first.
- 004 needs journal boundaries to make parallel tool execution recoverable.

## Compatibility rule
All plans are additive: existing extension points, tool names, plugin.yaml,
prompt paths, API routes, and `chat.json` stay valid. New settings default to
current behavior unless explicitly stated.

## Findings considered and rejected
See `AGENT-ZERO-IMPROVEMENT-AUDIT.md` § Findings considered and rejected.

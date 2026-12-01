# turn_journal.py DOX

## Purpose

- Own the append-only per-turn journal at `usr/chats/<context>/turn-journal.jsonl` for crash diagnostics and resume reporting.
- Store only event metadata (never prompt or tool payloads) so the file is safe to read and cheap to append.

## Ownership

- `append(context_id, event, **fields)` writes one `{"ts", "event", ...}` line and fsyncs; it is a no-op for an empty context id and never raises.
- `last_event(context_id)` returns the newest parsed record; `incomplete(context_id)` is true when the last event is not `turn_end`/`turn_resumed`.
- `compact(context_id, keep=None)` keeps the most recent complete turns (`A0_TURN_JOURNAL_KEEP`, default 20) and never touches `chat.json`.

## Contracts

- `chat.json` stays the compatibility surface; the journal is additive and must never become required for correctness.
- Events emitted by the agent path: `turn_start`, `model_start`, `model_end` (with `duration_s`, `first_chunk_s`, `usage`), `tool_start`/`tool_end` (with `tool`, `error`, `duration_s`) for both the batch path and the sequential text-protocol path, `turn_end`.
- The `event` key (not `kind`) is the authoritative field name; readers that look for `kind` see nothing.
- Failures are swallowed: a closed/unwritable journal cannot break a turn.

## Verification

- `tests/test_turn_journal.py`, `tests/test_tool_spans.py`; live check: a tool turn must show `tool_start`/`tool_end` between the model spans.

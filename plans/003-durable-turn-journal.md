# Plan 003: Add a durable per-turn journal with resume

> Executor: follow steps; run every verification; honor STOP conditions.
> Drift check: `git diff --stat 668525c6..HEAD -- helpers/persist_chat.py agent.py helpers/state_snapshot.py tests/`

## Status
- Priority: P1
- Effort: L
- Risk: MED
- Depends on: 001
- Category: reliability
- Planned at: commit `668525c6`, 2026-10-25

## Implementation
- `helpers/turn_journal.py`: append-only JSONL, fsync, `turn_start/end`, model/tool events, `incomplete()`, bounded `compact()` (`A0_TURN_JOURNAL_KEEP`, default 20).
- `agent.py`: hooks on monologue, model, tool, budget, and timeout paths.
- `helpers/persist_chat.py`: incomplete journals set `turn_journal_incomplete` and append `turn_resumed` in report mode (`turn_journal_resume`, default `report`).
- `chat.json` schema unchanged. Restart/load report path verified on 5002; replay is intentionally not implemented.

## Why this matters
`save_tmp_chat()` serializes the whole context and atomically overwrites
`chat.json` after a turn. A crash mid-turn loses tool progress, and every save is
O(history). LangGraph checkpoints each super-step; PydanticAI journals model and
tool calls; A0 only has whole-chat snapshots. Add an append-only journal while
keeping `chat.json` fully compatible.

## Current state
- `helpers/persist_chat.py:52-62` saves full context; `_write_atomic` at :335;
  `_serialize_context` at :452.
- `agent.py:406` monologue; `:1154` tool execution; no step journal.
- `plugins/_time_travel` provides snapshots but not crash resume of a live turn.
- `usr/chats/<id>/chat.json` is the compatibility surface; plugins read it.

## Scope
In scope: new `helpers/turn_journal.py`; `agent.py`, `helpers/persist_chat.py`,
`helpers/state_snapshot.py` (resume flag), tests.
Out of scope: changing `chat.json` schema, plugin APIs, UI.

## Steps
### Step 1: Journal writer
Create `usr/chats/<ctxid>/turn-journal.jsonl` with append-only records:
`turn_start`, `model_start`, `model_result` (response/tool calls/usage),
`tool_start`, `tool_result`, `turn_end`.
Use `os.open(..., O_APPEND)` + `fsync`; never rewrite old records.
Store only serializable data. No secrets/tokens.

**Verify**: unit test writes records and reads them back; file grows append-only.

### Step 2: Hook into the loop
Emit records from `monologue`, `call_chat_model_turn`, and
`process_llm_result_tools`. Keep `chat.json` save unchanged; journal is additive.
On clean turn end, mark `turn_end` complete.

**Verify**: one tool task produces ordered records; `chat.json` remains valid.

### Step 3: Resume incomplete turns
On `load_chat(ctxid)`, if the last journal record has no `turn_end`:
- restore the last completed model/tool result into history, or
- mark the turn aborted and surface a `turn_resumed` event without re-running
  side-effecting tools.
Default behavior for an aborted turn: no automatic re-execution; preserve
journal and let the user continue. Add config `turn_journal_resume` (default
`"report"`).

**Verify**: kill the server between `tool_start` and `tool_result`, restart,
select the chat; history is consistent, no duplicate tool execution.

### Step 4: Compaction
On successful turn end, optionally trim journal to the last N turns
(`A0_TURN_JOURNAL_KEEP`, default 20). Never break `chat.json`.

**Verify**: journal rotation keeps latest records; tests pass.

## Done criteria
- [x] `pytest tests/test_turn_journal.py` passes.
- [x] Restart + load on 5002: incomplete journal marked `turn_journal_incomplete` and appended `turn_resumed`; SIGKILL drill produced a valid completed journal. No auto-replay.
- [x] `chat.json` remains loadable by existing tests.
- [x] No plugin/API surface changed.

## STOP conditions
- Resume would re-run a non-idempotent tool; stop at report-only behavior.
- Journal writes slow turns materially; batch/fsync policy must be revisited.
- Any change to `chat.json` schema is proposed; reject.

# Plan 001: Bound the turn loop and emit per-turn metrics

> Executor: follow steps, run every verification, honor STOP conditions.
> Drift check: `git diff --stat 668525c6..HEAD -- agent.py helpers/settings.py helpers/extension.py tests/`
> Compare Current state excerpts before editing.

## Status
- Priority: P1
- Effort: S
- Risk: LOW
- Depends on: none
- Category: perf / reliability
- Planned at: commit `668525c6`, 2026-10-25

## Implementation
- `helpers/turn_metrics.py`: per-turn JSONL in `usr/metrics/turns.jsonl` (`A0_TURN_METRICS=0` disables, `A0_TURN_METRICS_FILE` overrides).
- `helpers/settings.py`: `agent_max_turns` (0 = unlimited) and `agent_turn_timeout_seconds` (0 = unlimited); env overrides `A0_MAX_TURNS`, `A0_TURN_TIMEOUT`.
- `agent.py`: budget/timeout checks return a normal `response` tool result; `turn_metrics` extension event at turn end.
- Verified on 5002 with `A0_MAX_TURNS=1`: response `Stopped after 1 model turns`, one API event, journal `max_turns`/`turn_end`.
- Tests: `tests/test_turn_metrics_journal.py`, `tests/test_tool_runtime.py`.

## Why this matters
`Agent.monologue()` has no model/tool call ceiling. An over-eager model can keep
calling tools indefinitely, and every extra call costs seconds. Hermes and
Claude both expose turn/budget caps (see audit sources). We also cannot prove
improvements without per-turn numbers; Hermes needed an external plugin to get
them. Add both behind additive settings and a new extension event.

## Current state
- `agent.py:406` `monologue()` loops until `process_llm_result_tools()` returns
  a final response; no iteration counter.
- `agent.py:1154` executes tool calls.
- `helpers/extension.py:230` runs extension hooks sequentially.
- `helpers/settings.py` owns defaults; add `agent_max_turns` (int, default 0 =
  unlimited for compatibility) and `agent_turn_timeout_seconds` (default 0).
- `tests/test_prompt_protocol.py` and `tests/test_stream_tool_early_stop.py`
  are the closest loop/prompt test patterns.

## Scope
In scope: `agent.py`, `helpers/settings.py`, `helpers/turn_metrics.py` (new),
`tests/test_turn_budget.py` (new), `tests/test_turn_metrics.py` (new),
`AGENTS.md` if a durable contract is added.
Out of scope: tool implementations, model transport, UI, chat schema.

## Steps
### Step 1: Add a metrics collector
Create `helpers/turn_metrics.py`:
- `TurnMetrics` with `start(session_id, context_id)`, `api_start/end`,
  `tool_start/end`, `turn_end(status)`.
- Append JSONL to `usr/metrics/turns.jsonl` (env `A0_TURN_METRICS_FILE` override);
  no-op when `A0_TURN_METRICS=0`.
- Fields: timestamps, context, iteration, model, tool, duration, status.
- Never raise into the agent loop.

**Verify**: `python -c "from helpers.turn_metrics import TurnMetrics"` → exit 0.

### Step 2: Wire loop counters and limits
In `agent.py` monologue:
- Increment `self.loop_data.iteration` (already exists); enforce
  `agent_max_turns > 0` before each model call.
- On limit, call the `response` tool with a clear budget message (or raise a
  handled exception) so existing plugins see a normal turn end.
- Emit `metrics.turn_end("max_turns")`.
- Do not count utility model calls against the tool-turn budget.

**Verify**: add `tests/test_turn_budget.py` with a fake model that emits tool
calls forever; assert the loop stops at `agent_max_turns` and returns a final
response.

### Step 3: Add an additive extension event
Call `extension.call_extensions_async("turn_metrics", self, metrics=...)` at
turn end. Existing plugins are unaffected; new plugins can consume metrics.

**Verify**: fixture plugin records one event per turn.

### Step 4: Settings + API
Add settings fields with defaults; expose via existing settings API. No new
route.

**Verify**: `pytest tests/test_prompt_protocol.py tests/test_model_call_extensions.py`
→ all pass; a test with `agent_max_turns=2` stops.

## Done criteria
- [x] `pytest tests/test_turn_budget.py tests/test_turn_metrics.py` passes.
- [x] `pytest tests/test_prompt_protocol.py tests/test_model_call_extensions.py` passes.
- [x] `usr/metrics/turns.jsonl` contains one record per tool turn in a smoke run.
- [x] No changes outside scope (`git status`).

## STOP conditions
- The monologue path is not the one used by the test harness.
- A plugin expects an infinite loop or treats a budget stop as an exception.
- The response-tool budget message would leak into user history unexpectedly.

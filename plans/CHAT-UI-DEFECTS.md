# Chat UI defects: "responding while using tools"

Status: fixing now. Captured 2026-10-31 from chat `NvVhdkch` (screenshot: commentary
text as the top answer block, `A0: Using parallel_tool_calls` above it, and three empty
`A0: Responding` rows).

## What the screenshot shows (evidence, log item indices of `usr/chats/NvVhdkch/chat.json`)

| # | type | heading | observation |
|---|---|---|---|
| 2 | agent | `A0: Using parallel_tool_calls` | native batch of function calls; `parallel_tool_calls` is A0's **synthetic** name for a multi-call batch (`helpers/llm_result.py:210`, `helpers/litellm_transport.py:696/1374`), not a model-invented tool |
| 3 | response | `A0: Responding` | commentary text ("I'll research these ChatGPT features…") written into the answer bubble |
| 4-15 | tool/util | … | skill + search calls; `util` rows say "Background task … finished. Collect it with the `task` tool" |
| 16, 19 | agent | `A0: Responding` | step items from the synthesized `response_stream` envelope |
| 17, 20, 31 | response | `A0: Responding` | **empty** answer bubbles |

So: yes, commentary and tool execution are concurrent by design on native turns; what is
not by design is that commentary is indistinguishable from a finished answer, and that
three empty bubbles are left behind.

## Defects

**D1 — commentary looks like a final answer.**
Native turns have no JSON envelope, so `agent.py` (native stream branch) writes public
commentary into a `type="response"` log item via `_native_bubble_write`. The UI renders
that item exactly like a completed answer, while tools are still running.

**D2 — empty `A0: Responding` rows.**
When the stream switches from commentary to a text envelope mid-iteration,
`_native_visible_text(full)` returns `""`, and the clear path calls
`_native_bubble_write("")` on an item that already had content, wiping it. Three items
(17, 20, 31) ended empty.

**D3 — misleading "Collect it with the `task` tool" notices.**
`helpers/parallel_tools.py::await_parallel_jobs` (line 697) announces every finished job,
including the ones it just awaited and whose results were already returned to the model.
The wording tells the model (and the user) to collect work that has already been consumed.

## Fix plan

1. **Never clear an existing bubble.** `_native_bubble_write` becomes create-only for
   non-empty text; the empty-display branch is removed. (No delete API exists on `Log`,
   so "not creating" is the only safe primitive.)
2. **Label in-progress commentary.** Commentary bubble heading becomes
   `<agent>: Working…`; `tools/response.py::after_execution` still rewrites it to
   `icon://chat <agent>: Responding` with the final content and `finished=True`.
3. **Accurate job notices.** `_announce_finished_jobs` gains a `delivered` flag;
   `await_parallel_jobs` marks its own jobs as delivered, so their notice reads
   "finished (results included in this turn)" instead of "collect it".

## Acceptance

- A native tool-using turn ends with exactly one non-empty `response` item.
- No `response` item is empty at turn end.
- While tools run, the live bubble reads `Working…`; after the answer it reads
  `Responding` with the final text.
- No `util` row instructs collecting a job that the same turn already awaited.
- `pytest tests/test_native_tool_ui.py tests/test_parallel_tool.py tests/test_task_runtime.py -q`
  passes; live turn verified on `:5000`.

---

# Follow-up: return-to-tab lag ("calls won't load until I wait")

Measured, not guessed.

## Numbers from the live data

| chat | items | log content |
|---|---|---|
| `0dc4Kro7` | 695 | **1.66 MB** |
| `fS3mzMh1` | 307 | 0.49 MB |
| last 50 items of `0dc4Kro7` | 50 | 0.09 MB |

Per-item caps were `CONTENT_MAX_LEN = 15_000` (tools/skills/terminal) and
`RESPONSE_CONTENT_MAX_LEN = 250_000`. Of those 695 items, **234 were `util` rows** —
one per parallel child announcing a job whose result the same turn had already received.

Mechanism: snapshots are incremental by `log_from` (`state_snapshot.py:297`). A hidden
or reconnecting tab resumes from a stale cursor and replays the missed window; with
1.66 MB of content that is a multi-second parse/render stall, and reasoning/tool rows
appear frozen until it drains.

## Fixes shipped

1. `helpers/parallel_tools.py` — a job whose results were already returned in the turn
   (`job.delivered`) no longer writes a `util` row. Removes ~1/3 of items in tool-heavy chats.
2. `usr/plugins/a0_log_diet` — plugin-toggled caps applied at `agent_init`:
   `content_max_chars: 6000`, `response_max_chars: 60000`; never raises framework defaults.
   Verified on a fresh turn: 6 items, 7 KB total, largest item exactly 6000 B.

## Still open

- A truly stale cursor still replays whatever the window contains. Next step, if it
  recurs: server-side log window (return the last N items plus a `log_start` cursor and
  let the existing message-window UI load earlier items on demand).

## Incident note

The first version of the log-diet hook was `async def` under `agent_init`, which is
dispatched synchronously (`agent.py:498 call_extensions_sync`) → "returned awaitable in
sync mode" and every `chat_create` 500'd until the hook was made a plain `def`.
Rule: `agent_init` hooks must be synchronous.

## Server-side log window (shipped)

- `helpers/log.py`: `Log.length` (cursor space).
- `helpers/state_snapshot.py`: `log_start` in the snapshot, `log_limit` in the request,
  `_windowed_log_output()`:
  - explicit `log_limit` → that page only (`log_from` + `log_limit`);
  - full request (`log_from == 0`) → last `A0_LOG_WINDOW` items (default 150);
  - otherwise unchanged.
  `_trim_old_items()` shortens everything except the last `A0_LOG_LIVE_ITEMS` (40) to
  `A0_LOG_OLD_CHARS` (800) for both `content` and long `kvps` strings, using the existing
  `<< N Characters hidden >>` marker. Serialization only — `chat.json` is untouched.
- `api/poll.py` accepts `log_limit`; snapshot schema and its test updated.
- Client: `webui/index.js` tracks `log_start` and exports `loadOlderLogs(limit)`;
  `webui/js/messages.js` exposes `setOlderLogLoader()` and calls it when the message
  window runs out of older items (`shiftMessageWindow("older")` fallback).

Measured on `0dc4Kro7` (695 items, 1.66 MB of log content):

| request | before | after |
|---|---|---|
| full, cold (hydration) | 5.91 s / 1860 KB | 5.65 s / 471 KB (hydration dominates) |
| full, warm | — | 0.18 s / 471 KB |
| older page (`log_from=100, log_limit=50`) | n/a | 0.19 s / 233 KB |

## Verified after the fixes (2026-10-31)

Empty response rows: chats created after the create-only change have **0** empty
`response` items (`847c9fdb`, `04a483e9`, `6c055103`, `464b98c7`, `32bef6c5`, …).
The pre-fix chat `NvVhdkch` still shows 3, as expected — old data is not rewritten.
Multiple `Responding` rows per chat are one per turn and correct.

Turn phases from 73 recent turns (`turn-journal.jsonl`):

| phase | median | p90 |
|---|---|---|
| turn_start → first model_start | 0.72 s | 3.64 s |
| tool_end → next model_start | 0.22 s | 3.38 s |
| model call | 4.23 s | 7.95 s |
| tool execution | 0.04 s | 0.30 s |
| whole turn | 6.61 s | 23.55 s |

Model calls dominate, so the lever is fewer round-trips, not faster Python.
Applied: plan critic now needs **3** file mentions by default (`min_files`), so its
mid-turn judge call stays off ordinary requests; advisory hooks are gated on substance
and run after the turn.

## Streaming lag: what was actually wrong (corrected)

Correction to an earlier note in this file: `drawMessageResponse` passes
`smoothStream: false`, so the **answer bubble never used `smoothRender`** — the
350 ms → 90 ms change affects step details only. The answer pane's cost was different
and is now fixed:

**Answer pane (the one you watch):** every state push ran
`marked.parse(fullText)` + `sanitizeHtml` + `renderLatexElements` + a full
`innerHTML` replace — O(answer length) per push, growing as the reply grows.

Fix, both ends:
1. The streaming response item now carries `kvps.finished = false`
   (`agent.py::_native_bubble_write`, `response_stream/_20_live_response.py`).
2. `drawMessageResponse` forwards `kvps` (it used to pass `undefined`).
3. `renderStandaloneMessageContent` streams **append-only plain text**
   (`textContent` + `appendData`, one node, no parse) while `finished === false`,
   then does the single full markdown pass when the item finishes.

Measured: streaming node present mid-answer and gone at the end, markdown elements
present only in the final render.

**Cadence:** 20 chars / 40 ms agent-side, 40 ms `StateMonitor` debounce
(~25 pushes/s, previously 16 chars / 20 ms and 25 ms).

**Do not add `collections_delta: true` to `poll()`:** it was tried and it broke
incremental rendering (the bubble stopped updating until the turn finished). Reverted,
with this note so nobody re-adds it.

**The long blank period before text starts is the reasoning phase** (no answer tokens
exist yet). Measured timeline: bubble sits at the greeting/user length for ~12 s, then
the answer streams in over ~2 s. That part is provider-side, not the render path.

### `smoothRender` (step details only)
- default paint throttle 350 ms → 90 ms
- the visible layer is reused during streaming instead of a new cross-fade layer per
  chunk (which piled up DOM nodes)

## Turn grouping: "END while still working" + two status blocks

Root cause: `isProcessGroupComplete()` treated a group as finished **as soon as it
contained a `.process-group-response` element** — i.e. the moment commentary started
streaming. The header flipped to END mid-turn, and the next step created a *second*
group (the "two statuses").

Fix:
- streaming response marks its container `data-response-pending="1"`; a group with a
  pending response is never complete; the flag is cleared when the finished markdown
  render lands, so END appears exactly once, at the end.
- the answer-bubble log item is now stored in `params_persistent` (`get_response_item`
  / `set_response_item` in `agent.py`), so later model iterations update the *same*
  bubble instead of creating one per iteration.

Verified in the real WebUI (tool + answer turn), badge transitions:

```
0 groups → 1 group GEN → EXE (tool) → GEN → GEN pending=1 (answer streaming) → END pending=0
```

Server-side confirmation for one turn: exactly **1 new response item** (863 chars,
`finished: true`); the second `response` in the chat is the greeting.

## Second UI pass (2026-10-31 evening)

Fixed, each verified in the live WebUI:

1. **"Finished true" text inside the answer** — forwarding `kvps` into `_drawMessage`
   made the kvps table render bookkeeping. The response bubble now passes
   `kvps: undefined` plus an explicit `streaming` flag.
2. **`streaming is not defined` console error on every push** (this was the
   "parsing error then normal again" the user saw): `_drawMessage` never declared the
   new parameter. Declared; console errors 0 during a full turn.
3. **Tab-return lag** — every `/poll` shipped the whole chat list (~78 KB) because the
   REST handler always included collections. `api/poll.py` now honours
   `collections_delta`, and the client asks for collections at most every 5 s:
   incremental poll 78.5 KB → **0.4 KB**. Window capped at 60 items (`A0_LOG_WINDOW`),
   full reconnect 222 KB / 0.01 s.
4. **Duplicate `A0: Responded` rows** — reproduced as two model iterations caused by a
   `response` call whose args arrived wrapped (`{"arguments": …}`), so the turn continued
   and answered again. The dispatch unwrap now decodes that shape; a plain turn is
   1 model call / 1 `Responded` row, a tool turn is `Using <tool>` + `Responded`.
5. **Answer container reuse** — one `.process-group-response` per group (no stacking).

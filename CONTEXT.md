# CONTEXT — Agent Zero fork (read this first)

Working checkout: `/home/walos/G/work/agent-zero-native` (branch `windows`, remote `fork` = walodayeet/agent-zero,
upstream `origin` = agent0ai/agent-zero). Bare-metal install, **not** Docker. Served by systemd user unit
`agent-zero.service` on `:5000` (`health` = `curl -s 127.0.0.1:5000/api/health`), login required (credentials in the unit/env, not in this file).
History of passes: `HANDOFF.md` (thirty-five passes, newest last). Per-window session analysis: `docs/session-analysis.md`.

## Non-negotiable rules (learned the hard way)

0. **Chat history lives in `history.topics[]` AND `history.current.messages[]`.** A parser that reads only
   `topics` reports real chats as empty — that mistake deleted 138 real chats in this session (all restored
   from `/tmp/a0-trash-backup-*`). Never bulk-delete on a classifier result: back up first, diff the
   candidate set against the backup, delete only obvious synthetic probes (`Say OK n`, `Hello!`-only,
   `Write N word note about X. No tools.`, `Reply exactly …`), and keep anything ambiguous.

1. **Never `git checkout HEAD -- <file>` here.** ~600 files carry uncommitted work; that command destroyed
   `messages.js`, `index.js`, `state_snapshot.py`, `chats-store.js` and cost a full session. Edit in place.
2. **Recover, don't re-derive.** Destroyed uncommitted files may exist in omp session artifacts:
   `~/.omp/agent/sessions/**/url-search/*.js` (that is how the 4174-line `messages.js` came back).
3. **Prove before claiming.** Run the thing: browser for WebUI, curl/turn for backend, `pytest` for contracts.
   Docs/prompt length or gate math is not behavioural proof.
4. **Never delete or probe user chats.** Throwaway chats only, and delete by exact id you created.
   Bulk delete requires: created today + every user turn matches a known probe string.
5. **Reverting scroll is sanctioned.** `webui/js/scroller.js`, `webui/js/message-window.js`,
   `webui/css/messages.css` must stay `0 diff vs origin/main`. Do not re-add anchoring/compensation.
6. **Only the chevron writes chat-tree state.** No auto-expansion anywhere (snapshot, selection, plugins) —
   that is what reopens every subagent list after refresh.
7. **Tests encode contracts.** Update a test only with an explicit product decision, never to silence a bug.

## Runtime configuration (live)

`/home/walos/.config/systemd/user/agent-zero.service` (after edits: `daemon-reload` + restart):

```
A0_HOST=0.0.0.0 A0_PORT=5000  A0_LAZY_CHATS=1  A0_LAZY_WEBUI=1
A0_PRELOAD_LLM_SYNC=1 A0_NATIVE_TOOLS=1 A0_LOG_WINDOW=60 A0_PREBUILD_UI=0
A0_COMPACT_TOOLS=1 A0_COMPACT_TOOLS_LIMIT=600
A0_COMPACT_TOOLS_EXEMPT=response,code_execution_tool,parallel,task,subagent
A0_PROMPT_TIMING=1  A0_UI_DEBUG_LOG=1
```
`ExecStart=.../run-baremetal.sh`, `Restart=on-failure`, `RestartSec=5`. Boot binds in 20–30 s; if it never
binds, `helpers/boot_watchdog.py` dumps stacks and exits 70 so systemd restarts a clean process.

Chat naming: `usr/plugins/_chat_naming/config.json` = `{"automatic_naming": true, "automatic_naming_mode": "once"}` —
user choice (name on the first user message only, never retitled afterwards). It is global; a project/agent-scoped
`config.json` would override it. Do not switch it back to `always` unprompted.

Compaction (`usr/plugins/a0_auto_compact/config.json`): `context_length: 250000` (hard-coded window, overrides
model presets that claim 1M), `threshold: 1.0`, `max_prompt_tokens: 250000`, `min_tokens: 20000`,
`cooldown_minutes: 10`, `in_loop: true`. Gate fires at exactly 250k prompt tokens.

## Architecture invariants worth not relearning

- **Bare metal**: `helpers/runtime.is_local_runtime()`; `/a0` is a display alias mapped to the install root
  (`helpers/files.py`); terminal runtime is the host TTY (`ssh_enabled: auto` → local).
- **Lazy chats** (`A0_LAZY_CHATS=1`): saved chats are not resident. Resolve by id with
  `AgentContext.use(id)` / `AgentContext.resolve(id)` (never `.get()`); read paths pass
  `create_if_not_exists=False`.
- **Snapshot log window** (`helpers/state_snapshot.py`, `api/poll.py`): full request (`log_from == 0`) returns
  the last `A0_LOG_WINDOW` items; `log_from > 0` returns only that delta (empty when nothing new);
  explicit `log_limit`/`log_page_from` returns an item-space page. `log_start` is item space, `log_version`
  is the update cursor. Client pages older rows via `webui/index.js::loadOlderLogs` →
  `messages.js::mergeOlderMessages`.
- **Chat list** is rendered by plugin `usr/plugins/a0_nested_projects` (`sidebarRows()`); `chats-list.html`
  is only the fallback when no list-view plugin registers. Rows mount in 40-row batches via
  `requestIdleCallback` — do not "optimise" by mounting all rows again.
- **Rendered log order**: DOM rows are strictly ascending by `data-log-no`. `appendToMessageGroup` only
  appends, so any path that would re-create an older row must fall back to `renderMessageWindow` — that is
  `hasOutOfOrderRender()` in `webui/js/messages.js` (checks the *filtered, visible* render set only).
- **Chat tree state**: `webui/components/sidebar/chats/chats-store.js`, key `a0:chat-tree-expanded:v3`;
  migration keeps only explicit `false` (a collapse is a user decision; `true` is ambiguous). Decisions are
  logged to `usr/logs/ui-debug.log` via `POST /api/ui_debug_log` (env-gated, 2 MB rotate).
- **Subagents**: statuses `working|done|idle|ready|offline|archived|error` (`store.effective_status`: running
  ⇒ working, finished ⇒ done, crashed `working` ⇒ idle). `list` = registered descendants + unregistered
  parented sidebar chats (archived). Sibling messaging is scoped to the shared root chat; a **busy target is
  queued, never re-entered** (`run_task` would overwrite the live DeferredTask). Completions arrive as **one**
  digest per batch (`helpers/notify.py`), not per child. `spawn` takes `role`/`inheritance`/`status`.
- **Delegation**: `subagent` (plugin `a0_subagents`) is the *only* delegation surface. `call_subordinate`
  is blocked by `usr/plugins/_tool_access/config.json` and its prompt is shadowed by the deprecation stub
  `usr/prompts/agent.system.tool.call_sub.md`; it must not appear in any prompt.
- **Tool docs are truncated** to 600 chars unless exempt (`A0_COMPACT_TOOLS`). `parallel`, `task`,
  `subagent`, `response`, `code_execution_tool` are exempt because their manuals carry the schema/examples.
- **Plugins resolve before core** for tools and prompts by path precedence; `usr/plugins/<name>` config wins.
- God-mode facts: `webui/js/messages.js` (recovered fork renderer, upstream-safe scroll), `webui/index.js`
  (send gate + `log_start` tracking), `helpers/state_snapshot.py` (windowing), `api/poll.py` (kwargs).
- Restart latency: boot is ~14 s with `A0_PRELOAD_LLM_SYNC=1`, `A0_PREBUILD_UI=0`; NEVER preload LiteLLM
  from a bare thread (importlib race / hung boot). a0_lcm writes+backfill run on an async worker
  (`A0_LCM_ASYNC=1`) because the first SQLite bootstrap is ~24 s; `standing_rules_block` must not
  bootstrap. The workdir tree cache lives in `helpers/workdir_cache.py` so boot warm and the prompt hook
  share one module instance. Native tool steps are projected from the transport's incremental envelope
  (`helpers/native_preview.py`). In native turns the final answer is itself an envelope; prefer
  `response_partial_text(full)` (decoded `tool_args.text`) over `_native_visible_text(full)` once it starts.
  Earlier commentary stops growing at that point and must not mask the live answer. Visible typing speed is
  provider- and turn-dependent; some providers deliver output in a short burst.
  a0_lcm's turn node is queued on the same ordered worker when the store is
  still cold (`queue_turn_node`), so it runs after that turn's `message` items without waiting for the next
  turn; it is skipped only when async writes are disabled (`A0_LCM_ASYNC=0`), in which case the next node
  still covers those rows (`store_id > high_water`). The checkpoint note is store-free and is written even
  when cold. The high-water mark comes **only** from the session's persisted depth-0 nodes (no context
  mark is written or read; `helpers/persist_chat.py` drops `_`-prefixed `context.data` keys on save, so a
  context copy could never be authoritative). The cold turn node writes the checkpoint itself and queues the
  node without text (a queued text copy could overwrite a newer note). `lcm_runtime.close()` retires the
  module (`_CLOSED`): queue helpers no-op, the worker discards pending items, `ensure_initialized()`
  returns `(None, None)` — plugin update/uninstall must not have LCM reopen its databases.
  Every `SummaryDAG` call that
  touches `self._conn` holds `_db_lock` (an `RLock`, so nested helpers are fine) — getters, `search`,
  `_search_like`, `_node_matches_source` and `close` included; the shared sqlite connection is not
  safe to use from two threads at once.
- Watchdog registry: **never hold `_WatchRegistry._lock` across observer calls** (`unschedule_all`/`schedule`/
  `stop`/`join`). The emitter thread re-enters `registry.dispatch()` and needs `_lock`, so holding it there is
  an AB-BA deadlock that wedges boot (intermittent, looked like a slow start). Mutations release `_lock`, then
  `_refresh_observer()` serializes observer ops on `_observer_lock`, taking `_lock` only for snapshots.
  Handlers must never run on the emitter thread (debounce 0 included); every delivery timer is tracked in
  `_delivery_timers` so `remove`/`clear`/`stop` cancel it, and the callback re-checks registration by
  identity. `debounce=0` means "deliver as soon as possible": cancellation wins only before that check.
  Path patterns are matched with a compiled globstar regex (`**/` = zero or more dirs, fnmatch-style
  `[abc]` classes), not `PurePosixPath.match` — the latter made `**/*.py` miss root-level files and the
  old matcher missed most plugin extension edits. Regression tests live beside the lock tests.
- Client log cursor: `log_version = len(updates)`. The update space is persisted with the log
  (`_serialize_log.updates`, shifted into the kept window); never renumber it while keeping the
  guid — a stale cursor yields empty deltas forever, which looks exactly like "answer needs a
  reload". Server clamps `log_from > version` to a full window. Do NOT reset the message render
  state because an incremental delta starts at item 0; only guid changes / explicit
  `resetMessageSyncState()` may clear it.
- Chat log resets: `Log.reset()` (compaction/context reset) starts a new guid and restarts item numbering at 0.
  Client cursors belong to the old log, so the state monitor MUST send a full window (`log_from=0`) on the first
  push after a guid change (`helpers/state_monitor.py::_log_reset_pending`), and every forced client resync must
  invalidate `lastLogVersion` (`resetMessageSyncState()`), or the forced full snapshot is skipped as already applied.
- A waiting push batch is **folded, never replaced** (`sync-store._mergePendingPush`). The server advances its
  cursor when it emits, so a discarded waiting batch loses its rows permanently — the truncated answer that only
  a reload fixed. Union by message key, newest content wins, incompatible runtime/chat/log queues separately.
- Terminal sessions live in agent-level state (`agent.get_data("_cet_state")`) and are shared by every
  concurrent `code_execution_tool` call of one agent. Calls are serialized per `(loop, context, session)` by an
  `asyncio.Lock` created for the running loop (a module-level lock reused across loops raises "attached to a
  different loop"), and the lock is taken **after** `agent.handle_intervention()`, so a paused agent cannot block
  other calls on that session. The wait loop is capped at 120 s.
  Shell teardown is scoped: skipped for `USER` contexts — closing them when one `parallel` job finished killed the
  PTY under its siblings with `running` still true, which is how "parallel + terminal" turns hung — and performed
  for subagent/task contexts, because `_cet_state` has no other closer and they would otherwise leak a shell per
  job for the life of the process.
- `parallel` children are read by `helpers/parallel_tools.extract_tool_calls`, which accepts the flat
  `tool_calls` shape **and** nested `tool_args`/`arguments` wrappers, a serialized array, and a truncated payload
  (via `helpers.dirty_json.DirtyJson`). The error echoes the keys that arrived — a model that emits the OpenAI
  envelope cannot self-correct from "provide tool_calls" alone. A salvaged batch appends
  `salvaged_call_note()` ("started N call(s) … payload was truncated"), so a model that lost a child call learns it
  instead of assuming the batch ran.
- `tools/response.py` rejects `{}`/`[]` as an answer (falling back to the streamed preview, then a repairable
  retry); a non-empty string is not proof of content.
- Skill pack: `usr/skills/a0-*` and `usr/skills/agent-zero-*` hold the 113 working skills for this fork (installed
  from the omp managed-skill library, validated with `helpers.skills.skill_from_markdown`). They are user data, not
  tracked. `usr/prompts/agent.system.skills.md` overrides the shipped skills prompt and states the agent runs
  inside that pack (search → load → follow, name the skill, code wins over skill). Catalog is names-only above
  `A0_COMPACT_SKILLS_AT` (30); the full list costs ~2.1k prompt tokens, cached.
- Sidebar ages are computed from `Date.now()` inside an `x-text` binding, so `chats-store.ageText()` must read the
  reactive `_clockVersion` (bumped by `startAgeClock()` every 15 s) or the label freezes on first render.
- Recovery must not blank the pane: `resetLogCursor()` drops the log cursor only; `resetMessageSyncState()` also
  clears the painted window and is for a real chat switch / log reset. Heal, settle repair, seq gaps and epoch
  mismatches use the cursor-only reset — using the other one left the chat empty for seconds ("semi reload").
- A re-created row must inherit the reader's expansion state: `messages.js` captures group/step/body expansion of
  the element it replaces and re-applies it, otherwise a manual expand is lost on the next state push.
- Turn end settles the pane against the server: one `/poll` tail read compares the answer *ending* (markdown
  shortens text, so length is not proof) and, on mismatch, one `resetMessageSyncState()` + `poll()`. `_heal`
  returns whether it ran so a cooldown-suppressed repair cannot mark a row verified forever.
- `set_messages_after_loop` is awaited per render batch: a plugin that sweeps the whole chat inline (a2ui_zero did,
  1–7.5 s per push) stalls the renderer and pushes get folded/lost. Plugin decoration there must defer
  (`requestIdleCallback`) and keep only the newest batch.
- Sidebar `chat_row_rendered` seam buttons go on the row container, never inside `.chat-list-button` (that element
  is the row's select target; a button there swallows the click and chat switching silently fails).
- State-push seq cursor advances only after `applySnapshot` completes. Early exits that did not reach the pane
  return `{ skipped: true }`; sync store leaves `lastSeq` behind and forces full resync. A legitimately applied
  no-op (`updated: false`, not skipped) still advances. A log-guid reset performs its own full handshake; do not
  overwrite that new `seq_base` with the stale push seq.
- Sidebar rows show a relative age (`ageText` / `rowMeta` → `formatAge`); project sections sort by
  their newest session. `_INDEX_META_CACHE` must be seeded from the on-disk index when first touched —
  warming it empty truncated `indexed_chat_outputs()` to one chat (subagent discovery, lazy hydration).
- Sidebar order/nesting: parent links live in chat `output_data` (`parent_context_id`,
  `parent_context_kind`, `parent_context_label`); sibling order in `usr/state/chat_nesting.json`.
  Dragging = reorder (top/bottom third) or nest (middle). The scoped project view renders the
  sidebar in this install and memoises rows — any order change must bump
  `sidebarStore.rowOrderVersion`, and manual order must bypass `dateRows` (it re-sorts by recency).
  Empty `order` = recency + date dividers (default); any entry = manual mode. The scope view's Pinned
  block is a flex sibling of the scroll area and must stay independently scrollable
  (`max-height` + `overflow-y:auto`).
- NEVER run streaming/render experiments in a user's existing chat: create a scratch chat, delete it afterwards.
- Pre-model cost (per user message): tool identity + policy decisions memoized per turn and by tool-dir
  signature (`helpers/tool_policy.py`), tool-schema signature memoized per turn
  (`helpers/responses_tools.py`), boot prewarm parses presets/plugin manifests (`helpers/plugin_prewarm.py`),
  workdir tree cache is root-mtime + 900 s TTL, browser listing cache is invalidated by browser tools,
  auto-compaction announces "Compacting chat history…". Do NOT cache the rendered system prompt across
  turns: `system_prompt` extensions inject per-context state (superordinates, integrations, project).
- Chat-open cost: server hydration ~0.12–0.18 s per chat after the first (LCM backfill is incremental,
  plugin meta is cached, index updates are no-ops when unchanged, log window serialises only its slice);
  new-tab open adds the ~250-module client bootstrap (~1.5 s). Prefer in-app workspace tabs for chat-to-chat
  navigation.
- Boot path: version-aware splash (`usr/.a0_ui_bundle.version` + `get-ui-bundle-version` message) skips the
  bundle download when the worker already serves that version; warm first sidebar row ≈1.5–2 s, ~250-module
  graph is the remaining cost.
- `webui/sw.js` serves the prebuilt bundle (2.4 MB, `usr/.a0_ui_bundle.json`); after UI edits delete that
  file and restart, then hard-reload — a stale worker can serve old module bodies.

## Debugging aids

- Tree/perf decisions: `tail -n 40 /home/walos/G/work/agent-zero-native/usr/logs/ui-debug.log`
  (`action`: `init`, `toggle`, `apply-slow`, `apply`).
- Turn internals: `usr/chats/<id>/turn-journal.jsonl`, `usr/metrics/turns.jsonl`,
  `journalctl --user -u agent-zero.service -n 100`.
- WS/state traces: set `A0_WS_DEBUG=1` in the unit, restart, read journal (`state_request`, `emit state_push`).
- Boot stall: watchdog dump in journal; `py-spy` needs sudo (`ptrace_scope`).
- WebUI probes: `tab.run` callbacks are serialized (no closures, page globals invisible); measure with
  in-page `performance.now()` loops and DOM datasets, never `page.on`.

## Verification (canonical)

```
curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:5000/api/health        # 200
.venv/bin/python -m pytest tests usr/plugins/a0_auto_compact/tests \
    usr/plugins/a0_jev_memory_router/tests usr/plugins/a0_subagents/tests \
    usr/plugins/a0_chat_actions/tests usr/plugins/a0_task_dashboard/tests \
    usr/plugins/a0_lcm/tests -q                                             # last: 3783 passed, 7 skipped
node --check webui/index.js webui/js/messages.js webui/components/sidebar/chats/chats-store.js
```
Post-v2.16 baseline: `pytest tests` = **4085 passed, 28 skipped, 3 xfailed** on the port worktree.
`plugins/` has its own suite outside the canonical run. `usr/plugins/a0_lcm/tests` passes standalone
(30 passed) but fails when run after `tests/test_default_prompt_budget.py`, whose autouse fixture calls
`modules.purge_namespace("usr.plugins")` and leaves later test modules holding pre-purge references — a
pre-existing ordering sensitivity, not a product bug.

## Autologin fixed (2026-11-25)

Logging in worked, but every restart logged you out. THREE independent per-process values rotated, and all
three had to be fixed — fixing only one still leaves you at /login:

1. **Cookie signature.** `helpers/ui_server.py` did `secret_key = os.getenv("FLASK_SECRET_KEY") or
   secrets.token_hex(32)`, and nothing supplied `FLASK_SECRET_KEY`, so every start minted a new signing key
   and invalidated every cookie. Fixed by persisting `FLASK_SECRET_KEY` in `usr/.env` (64 hex).
2. **Session cookie NAME.** It was `"session_" + runtime.get_runtime_id()`, and `get_runtime_id()` is
   `secrets.token_hex(8)` cached per process — so the cookie was renamed on every restart and the browser's
   old one was never even looked up. Proven: `session_e0975838bded82be` -> `session_d0220ac158abe727`.
   Now `runtime.get_persistent_id()` (reads/persists `A0_PERSISTENT_RUNTIME_ID`).
3. **CSRF cookie NAME**, on three sites that must agree: `api/csrf_token.py` returns `runtime_id` to the
   client (which writes `csrf_token_<id>`), `helpers/api.py::csrf_protect` reads it, and `helpers/ws.py`
   reads it for every WebSocket event. All three used `get_runtime_id()`; with only the session cookie
   fixed, a restart would pass `requires_auth` and then 403 every POST and WS event. All now
   `get_persistent_id()`.

Per-process ids were left alone where they are liveness signals, not client state: `ws_manager.py`
`runtimeId` in the server_restart event and `_10_state_sync.py` `runtime_epoch`.

**Instance ids must be distinct.** All three `.env` files shared one `A0_PERSISTENT_RUNTIME_ID`
(`5168f08e...`), so deriving cookie names from it would have made :5000 and :5001 on 127.0.0.1 clobber each
other's sessions. The mobile instance now has its own (`1c0ba421...`); live kept the original.

**Fourth defect: the cookie had no `Expires`.** Flask's `get_expiration_time` returns None unless
`session.permanent` is set ON THE SESSION OBJECT; the app-config `SESSION_PERMANENT=True` is inert alone, and
nothing ever assigned it. So the cookie was a browser-session cookie
(`Set-Cookie: session_...; HttpOnly; Path=/; SameSite=Lax`, no Expires/days) that the Launcher's WebView
discarded on close — which is why autologin stayed broken even with a stable name and signature. Login now sets
`session.permanent = True`, and `PERMANENT_SESSION_LIFETIME` is env-configurable (`A0_SESSION_LIFETIME_DAYS`,
default 30; was a hardcoded 1 day, which logged the Launcher out daily). Verified: `Expires=Fri, 25 Dec 2026`
now present, and with a persistent browser profile a server restart + reopen lands on `/` still logged in.

The Launcher itself stores only `AGENT_ZERO_LAST_CONTEXT_HOST=http://127.0.0.1:5000` and the last context id
in `~/.agent-zero/.env` — no credentials, no session. It authenticates through the WebView it opens, so the
server-side cookie must be persistent for its autologin to work at all.

Verified: identical cookie+token across **three** restarts returns 200 at `/`, 200 on a CSRF-protected POST,
and a real browser turn answered (`AUTOLOGIN_OK`) with no CSRF/403 console errors; journal shows
`WebSocket connected`. Same four-part patch applied to `/home/walos/G/work/agent-zero-mobile` with its own
`FLASK_SECRET_KEY`.

Tests: `tests/test_session_cookie_stability.py` (3) plus `tests/test_http_auth_csrf.py` updated to mirror the
stable cookie name (it previously pinned the rotating one).

## Non-blocking stdout killed tasks (fixed 2026-11-25)

`[Errno 11] write could not complete without blocking` (`BlockingIOError` / `EAGAIN`) appearing in logs and
subagent reports. **The PTY was not the culprit** — `_code_execution/helpers/tty_session.py` already retries
`os.write` on `BlockingIOError` (`:342-346`). The real path was logging:

- the unit runs `StandardOutput=journal`, so systemd gives the daemon a **non-blocking unix socket** on fd 1
  (`/proc/<pid>/fd/1 -> socket:[...]`, `fdinfo` flags `0o6002` = `O_RDWR|O_APPEND|O_NONBLOCK`); a plain
  python process under the same manager stays `0o1`, and neither systemd nor uvloop sets it on its own.
- `A0_WS_DEBUG=1` **plus** development mode makes `ws_debug` emit a `PrintStyle.debug` line per state push.
  Once journald's socket buffer fills, the buffered `print()` raises `BlockingIOError`, which propagated out
  of `state_monitor._flush_push` / `_schedule_debounce_on_loop` and killed the async task doing real work.
- `helpers/print_style.py` now routes every write through `_emit_stdout`, which uses `os.write` (a retried
  buffered `print()` re-emits stale bytes — observed as duplicated log lines), retries for a 50 ms budget,
  then **drops** the line and increments `_dropped_writes`. `_add_padding_if_needed` held the last bare
  `print()`.
- Regression test: `tests/test_print_style_nonblocking.py` (control case asserts a raw write really EAGAINs).

Do not "fix" this by turning off `A0_WS_DEBUG`: the crash needs only enough output to fill the buffer.

## Turn lag: per-line logging cost (fixed 2026-11-26)

Reported as "turns seem laggy and slow". Prompt build is *not* the cost (1.3 s); the model call is
(median **10.2 s**, max 57 s over 40 calls). One thing was ours and is fixed:

- `PrintStyle.debug` cost **1.26 ms per line**, and **1.14 ms of that was `mask_values`**: it called
  `_nomask_keys()` (parses `A0_SECRETS_NOMASK`) and `getpass.getuser()` once **per stored secret per
  line** — 40 secrets here. `A0_WS_DEBUG=1` is set in the *user systemd environment* (not the unit), and
  `is_development()` is just `not is_dockerized()`, so bare metal always logs: **11.8k lines / 6.6 MB per
  boot**, all inside the event loop.
- Fix: hoist both invariants out of the per-secret loop (`secrets.mask_values`) and pass them into
  `should_mask(..., nomask=, username=)`; skip the scan entirely when no secrets are stored.
  Measured **1141 us -> 50 us** per masked line (23x). Whole debug line now 120 us, so a 60-push turn
  costs ~7 ms instead of ~75 ms.
- `_emit_stdout` is fail-fast: one EAGAIN sets a 50 ms suppression window and later **chatty** lines are
  dropped without a syscall. Retrying with `time.sleep` inside the loop was the wrong fix (it stalled the
  loop that drains the socket). `error`/`warning` are marked `critical` and always attempt a write — a
  blanket window would swallow exactly the line that explains a fault.

## Turn-lag tails: which extension owns them (measured 2026-11-26)

Per-hook extension cost lives in `/tmp/a0-ext-timing.log` (only when the timing flag is on). Distribution
over the whole file (17 days, fields: `ts hook Extension seconds`):

| extension | calls | max | sum |
|---|---|---|---|
| `AutoCompactAtTurnStart` | 353 | **163.7 s** | 838 s |
| `AutoCompactInLoop` | 3000 | 42.9 s | 125 s |
| `PlanCritic` | 2978 | **26.5 s** | 396 s |
| `BrowserContextExtras` | 2999 | 10.8 s | 170 s |
| `IncludeWorkdirExtras` | 2978 | 3.3 s | 35 s |
| `MnemosyneAutoRecall` | 2978 | 3.0 s | 44 s |

Read the tail, not the mean — and check recency before blaming anything:

- **`PlanCritic` is not a per-turn tax.** `should_review` (`helpers/critic.py:116-136`) requires
  `iteration == 0`, `always: false`, and **>= `min_files` (3) file mentions in the user message**. It cost
  0.002-0.003 s on single-file turns, and only 10-26 s on multi-file turns when it fires. That is a
  deliberate extra model round trip on such turns, not general lag.
- **`AutoCompactAtTurnStart` 40-163 s entries are rare**: only 12 events exceeded 10 s across 17 days, and
  the worst was 2026-11-11. It is a threshold-triggered compaction (250k tokens), not steady overhead.
- **Current per-iteration extension total (last 2 h): median 0.95 s, max 3.2 s**, dominated by
  `MnemosyneAutoRecall` (0.5-3.0 s). If turns feel slow, measure this window, not the 17-day aggregate.
- The **model call** still dominates end to end: median ~7.3 s per API call at ~32k prompt tokens with
  ~90% cache hit. The gateway itself is fast (1.6-2.6 s warm on a 9k prompt), so the cost is prompt size
  and breadth, not transport — `a0_fast_transport` is disabled and would not help.

## Streaming: "the answer appears out of nowhere" (provider, not us)

Proven with a direct gateway probe (`/v1/chat/completions`, `stream: true`):

| model | reasoning deltas | content deltas | content arrival |
|---|---|---|---|
| `deepseek-v4.1-flash` | 5, first at 5.93 s | 9 | **5.96 s .. 6.20 s** |
| `gemini-3.8-flash-high` | 0 | 4 | 3.47 s .. 3.64 s |

DeepSeek produces the whole answer in **~0.24 s** after ~6 s of reasoning. The app already requests
`stream=True`, repaints every 90 ms (`smoothRender`), and pushes each chunk immediately (`follow_up` push
bypasses the 1 s collections cap). So there is nothing left to smooth on our side for this model: the
tokens genuinely arrive in one burst. Making it *look* progressive would mean animating text the model
already sent — a UI fiction, not a fix.

## "Show more" (measured, no defect found)

Checked on real chats (`j9Q8vhnV`, 6.4k tool rows) with Chromium:
`setupCollapsible` — click toggles `.expanded` on the inner `.message.message-collapsible`, body grows
240 px -> 586 px, and the state **survives** a subsequent push-driven re-render.
`PROCESS_GROUP_STEP_PAGE_SIZE` is 50 and the busiest group held 40 steps, so no group paging button was
due; that is why `btns: 0` there. Note `data-message-key` sits on the **container** while `.expanded`
lives on the inner `.message` div — measuring the container reports `expanded: false` even when expanded,
which is an easy way to "reproduce" a bug that is not there.

## LCM messages_fts disappeared (repaired 2026-11-25, cause unidentified)

`usr/plugins/a0_lcm/data/lcm.db` lost its `messages_fts` virtual table while the three `msg_fts_*` triggers
survived. Every `INSERT`/`UPDATE`/`DELETE` on `messages` then failed with
`OperationalError: no such table: main.messages_fts` (the insert trigger writes into it), so **capture was
silently dead** — fail-open callers logged `a0_lcm snapshot failed (fail-open)` and moved on.

- Timeline: first seen `09:07:04` (daemon up since `08:40:44`), but `metadata.fts_integrity_checked_at:messages_fts`
  recorded a **pass** at `09:09:43`, then it was missing again by `16:46`. So it recurred within one boot.
- No code path produces this state: `_drop_fts_artifacts` (`db_bootstrap.py:2969-2971`) always drops the
  triggers **and** the table together, and `_check_disk_space` guards the degraded branch (209 GB free here).
- Repair (service stopped, so no lock): `ensure_external_content_fts(conn, build_message_fts_spec())` →
  86,597 rows reindexed; a `MATCH` query returns hits, so the shadow index is genuinely populated.
- **Cause unidentified; may recur.** If it does, check `fts_integrity_checked_at` against the first
  `no such table` line — a pass *after* a failure means something re-created and re-dropped the index.
- Note: `select count(*) from messages_fts` is meaningless for an external-content table (it reads through
  to `messages`); prove the index with a `MATCH` query, not a count.

## Stale workdir_path (fixed 2026-11-25, the other half)

`usr/settings.json` still held `"workdir_path": "/home/walos/tmp/agent-zero/usr/workdir"` — an old install
OUTSIDE the repo root, so it had no `/a0` alias. Two consequences, both feeding the "agent writes to the
wrong directory" report:

- the rendered prompt said `save files in /home/walos/tmp/agent-zero/usr/workdir`;
- `_75_include_workdir_extras.py` **scanned that directory and injected its file tree** into every turn,
  so the agent literally saw that folder's contents and worked there.

Meanwhile tools that resolve `/a0/usr/workdir` (and `files.get_abs_path("usr","workdir")`) write to
`<install>/usr/workdir`, which is where the real work was landing. Hence two populations: 1798 files in the
install workdir vs 68 in the stale one, and chats that mention both paths.

Fix: deleted the `workdir_path` key from `usr/settings.json` so `settings.py:647`'s
`get_abs_path_dockerized("usr/workdir")` default applies. The prompt now renders
`/home/walos/G/work/agent-zero-native/usr/workdir`, whose `/a0` form is `/a0/usr/workdir`, and it equals
`files.get_abs_path("usr","workdir")` — prompt, tree scan and shell all name one directory. Verified: the
injected tree now lists the install workdir's contents (german/, benchmarks/, documents/).

User data was migrated, not orphaned: the 27 items unique to the stale dir (incl. `fix_a1.py`,
`TEST_REPORT.md`, `user-tooling.promptinclude.md`, `apitest/`) were **moved** into `usr/workdir` with
no-overwrite semantics (0 collisions), leaving the stale dir empty. Install workdir went 1798 -> 1867 files.

Plugins that read the key all fall back to `files.get_abs_path("usr","workdir")` when it is absent
(`a0_git_status.get_actual_workdir_path`, `a0_patch`, `a0_repo_map`), verified by resolving it live.
`helpers/file_browser.py::_configured_workdir_root` returns None for a path inside the base, so its
extra-browsable-root branch is now a no-op — as designed.

This half is a **settings/data change, not code**: it lives in `usr/settings.json` (gitignored) and does not
travel with the repo. A rebuild from defaults gets the correct value automatically, since the default is
already right.

## Project workdir prompt (fixed 2026-11-25)

The agent wrote to `/a0/usr/workdir` even though the prompt names a different directory. Three things were
true at once, and only the third was a bug:

1. **The project symlinks are correct.** `usr/projects/*/workspace` all point at the right real folders
   (`Agentic -> /home/walos/G/Agentic`, `Life -> /home/walos/G/Obsidian/Life`, ...). Nothing needed relinking.
2. **`/a0` is a symlink to the install root** (`/a0 -> /home/walos/G/work/agent-zero-native`), so
   `/a0/usr/workdir` and `<install>/usr/workdir` are the same directory. The configured workdir
   (`/home/walos/tmp/agent-zero/usr/workdir`) lives OUTSIDE the install, so it has no `/a0` form at all.
3. **The prompt ignored the chat's project.** `prompts/agent.system.main.tips.py` had its project-aware
   branch commented out, so `{{workdir_path}}` was always `settings.workdir_path`. Meanwhile
   `code_execution_tool.ensure_cwd()` DOES honour the project. Consequence, measured: three chats in the
   `Personal` project (`AYluYJ8Q`, `lFnNA7vK`, `0F151770`, all `data.project: "Personal"`) wrote 1798 files
   into `usr/workdir` and nothing into their own project folder; their transcripts reference both paths.

Fix: the plugin resolves `projects.get_context_project_name(agent.context)` -> `get_project_folder()` and
returns that (a0-normalised in development), falling back to `settings.workdir_path` for chats with no
project and when anything raises. `_agent` reaches the plugin because `Agent.read_prompt` already passes it.
Prompt and shell now agree: in-project both name `usr/projects/<name>`, out-of-project both name the
configured workdir.

**Verified on the spare instance (`agent-zero-mobile`, :5001), not the live one**: created a throwaway
project, confirmed the prompt flips from `/home/walos/tmp/agent-zero/usr/workdir` to
`/a0/usr/projects/PromptProbe` while `ensure_cwd()` returns the matching real path, and a real
`code_execution_tool` run wrote `workdir_probe.txt` into the project folder (`pwd` = project).

Tests: `tests/test_workdir_prompt_project.py` (4; the project case fails without the fix).

Known residual: the configured workdir is still `/home/walos/tmp/agent-zero/usr/workdir`, outside the
install. That is a user setting, not a defect, but it means non-project chats and the `/a0/...` prefix in
tool docs never coincide — and `a0_cleaner`'s staging/profile areas resolve against the install root, not
that folder.

## WebUI load time (fixed 2026-11-24)

Measured before/after on this host (headless Chromium, `domcontentloaded` → sidebar painted):

| | before | after |
|---|---:|---:|
| DOM ready | 4.13 s | 2.23 s |
| sidebar rows painted | 6.69 s | 3.63 s |
| total requests | 610 | 356 |
| component requests | 317 (63 unique) | 63 (63 unique) |
| `chat-tree.html` fetches | **215** | **1** |

1. **`helpers/git.py::get_remote_releases` shelled out to `git ls-remote` against GitHub with no
   cache**, 3x per WebUI load. `get_update_info()` measured 5.6 s because of it, and the self-update
   panel (`self-update-store.js` `init()` → `refresh()`) is mounted on load. Added a TTL cache
   (`REMOTE_RELEASES_TTL_SECONDS = 300`) keyed on lowercased `(author, repo)`; **successes only**, so a
   transient network failure is retried rather than pinned. Repeat load: 4.47 s → 0.03 s.
2. **`webui/js/components.js` fetched each component once per *target element*, not per URL.**
   `chat-tree.html` includes itself recursively for child chats, and the chat tree renders one row per
   chat, so 152 sibling rows each missed `componentCache` (all before the first `await fetch` resolved)
   and issued their own request — 215 real network fetches of the same file. Added URL-keyed
   single-flight (`inFlightComponents`); the resolved text still lands in `componentCache`.
3. **`a0_git_status` cache TTL raised 10 s → 120 s** (`usr/plugins/a0_git_status/config.json`). Its
   `inspect_repo_sync` costs ~640 ms on this 957-entry dirty tree (GitPython `index.diff("HEAD")` walks
   the whole index; the `git status` CLI is 82 ms), so any >10 s gap re-paid it. Warm call: 0.66 s → 0.009 s.

Not changed, deliberately: the ~150 KB `state_push` payload (287 chat rows x 523 B of sidebar metadata,
`logs_len=0`). It is the sidebar's data, not waste, and trimming the row shape is a protocol change.
Remaining duplicates after the fix are three small API endpoints (`a0_chat_actions/flags` x7,
`_pin_to_top/get_pins` x4, `a0_nested_projects/tree` x3).

Tests: `tests/test_git_remote_releases_cache.py` (3; two fail without the cache read) and
`tests/test_webui_component_loader.py::test_component_loader_single_flights_fetches_by_url`.

## Chat rendering fixes (2026-11-24)

Two user-visible WebUI defects, both proven live and covered by regression tests:

1. **Raw UUID in the sidebar.** `helpers/persist_chat.py` used `data.get("name") or ctxid` (and
   `getattr(context, "name", None) or context.id`), so a chat persisted before naming existed displayed its
   context id verbatim — `E7E4FAB2-3AB1-4170-A9CC-508A8F0B8179` in the chat list. Both now emit `""` so
   `chats-store.js::displayName()` falls back to `Chat #N`. `refresh_chat_index()` also re-derives a cached row
   whose `meta.name` still equals its id, because the index only re-read `chat.json` when its signature
   changed — without that the stale UUID survived every restart. Verified live: sidebar shows `Chat #0`.
   Tests: `tests/test_chat_index_lazy.py` (3 new; two fail without the fix).
2. **Literal `content_copy` text in the process-group header.**
   `usr/plugins/a0_ui_seams/.../seam_group_actions.js` assigned the Material Symbols ligature name as
   `textContent`, which renders the string itself when the icon font has not resolved it. Now an
   `x-icon[name="content_copy"]` element per `webui/js/AGENTS.md`. Verified live: the header renders a copy
   icon in a button. Test: `tests/test_ui_seam_row_actions.py::
   test_process_group_seam_icon_is_an_element_not_literal_text`.

**Measured clean, do not "fix" these** (each was investigated and disproven on the live instance):
the what's-new modal opens once and Skip closes it and persists `a0_whats_new_seen_version`; its `Done`
button on a non-final slide is `Next` and correctly advances instead of closing; the closed modal leaves a
`display: none` backdrop that intercepts nothing; `?ctxid=` deep links load the right chat (the query string
is then cleaned off the URL); code blocks are not clamped (`clientHeight == scrollHeight`) and their 0.85
opacity on `.message-agent-response` is deliberate styling; markdown tables scroll inside
`.message-markdown-table-wrap` (`overflow-x: auto`) rather than clipping; literal ligature text inside
`<x-icon>` is the font mechanism, not leaked text.

## Image transport (fixed 2026-11-22)

`helpers/images.py::to_data_url` base64-encoded the original file with no resize. It runs from
`models.py:502` (`images.prepare_content`) on every message of every request, so a chat that had loaded
images re-uploaded all of them, at native phone-screenshot resolution, on every model call.

Measured on the live gateway (chat 038A8F99, 6 phone screenshots at 1290x2796):

| payload | request size | median TTFT |
|---|---|---|
| native PNG (old behaviour) | 6.69 MB | 12.89 s |
| same pixels, JPEG q85 @1 MP (now) | 0.98 MB | 3.7-7.8 s |

Isolated proof that bytes (not image tokens) drive it: identical `prompt_tokens` 7355 and identical
`image_tokens` 5952, only encoding changed -- PNG 5.64 MB = 10.76 s vs JPEG 1.40 MB = 5.07 s.

`to_data_url` now calls `shrink_image_bytes` -> `compress_image(max_pixels=1_000_000, quality=85)`, emits
`data:image/jpeg` from the *compressed* bytes (never the source filename's MIME), keeps files under
`SHRINK_SKIP_BYTES` untouched, and falls back to the original bytes on any decode/encode error. Results are
memoized on `(path, mtime_ns, size)` with a 64-entry cap: encoding is ~300 ms per screenshot and one turn
made 94 model calls (cold 905 ms for 8 images, warm 0.4 ms).

Regression cover: `tests/test_image_transport_shrink.py` (5 tests; two fail if the shrink is removed).
Pre-existing unrelated failures: `tests/test_ui_bundler.py` plugin-asset case, and 6 errors in
`tests/test_vision_load_image_refs.py` from its `coerce_bool` module stub.

## Upstream v2.16 port (2026-11-18)

Merged `v2.16` (3128 commits since v2.14) in worktree `/home/walos/G/work/a0-port216`, branch `port/v2.16`,
commit `866c3a86`. Rollback for the live tree: `/tmp/a0-backups/live-2026-11-18-1214.tar.gz`; pre-merge
stash commit `53606b8f`, branch `wip-pre-v2.16`.

Resolution rules that were applied (repeat them on the next port):

- **Fork superset wins** where the fork implementation is richer: fail-closed response guard
  (`tools/response.py`), `parallel` arg salvage (`helpers/parallel_tools.py`), per-permission browser
  context cache, `helpers/watchdog.py` lock discipline, sync-store recovery invariants (`resetLogCursor`,
  settle-on-transition, quiet stall), lazy-chat `AgentContext.resolve`.
- **Upstream wins** where it rewrote the feature: all `_telegram_integration` scope code, `_scheduler`
  catch-up, connector default-policy prompts, `_memory` direct imports, Time Travel storage controls.
- **Untracked plugin collisions (`DU`)** take upstream wholesale, then fork deltas are re-applied on top —
  this is where `AgentContext.resolve` and `compareNewestFirst` were lost and had to be restored.
- Fork-only `AGENTS.md` preamble (`Read First`, `Skill Pack`) must be merged back by hand: upstream's
  rewrite deletes it.

Upstream assertions that were stale or pinned a design the fork replaced (fixed in the port, keep these):

- `tests/test_watchdog.py` (new in v2.16) asserted per-root observer reconciliation and no `unschedule_all`.
  The fork rebuilds the watch set outside the registry lock to avoid an AB-BA deadlock; the test now asserts
  root coverage and that the registry lock is free during observer calls.
- `tests/test_tool_policy.py` asserted `runtime.call("list")` while upstream's own source passes
  `restore=False, touch=False`.
- `tests/test_secrets.py` needs `_masking_values` in the value→key map, otherwise comma-separated
  API-key pools are masked as one whole string.
- `tests/test_browser_tool_output.py::test_browser_worker_propagates_cancellation_and_waits_for_cleanup`
  fails on a pristine v2.16 tree (the runtime's idle-cleanup task counts as pending); it now asserts the
  task count returns to its pre-call baseline.
- `tests/test_remote_input_policy.py` shadow test injected a per-file override; the fork resolves tools by
  directory precedence, so the shadow must be a directory.

Two regressions pin the restored deltas:
`tests/test_lazy_chat_resolution_and_boot_watchdog.py::test_scheduler_resume_resolves_a_saved_chat` and
`::test_telegram_binding_resolves_a_saved_chat` — both fail without the fix and pass with it.

**Plugin-test isolation (fixed 2026-11-18):** `usr/plugins/a0_superordinates/tests/test_hero_handler_messaging.py`
swapped `agent.LoopData`, `agent.AgentContext`, `sys.modules["agent"]` and `sys.modules["helpers.extension"]`
with stubs and restored none of them, so every later module importing `LoopData` failed with
`TypeError: LoopData() takes no arguments` (6 failures in `a0_typesafe_skill_router`). The `finally` now
restores all four. Remaining known failure: `a0_action_gate` compares shipped `default_config.yaml` deny
patterns against the user's own `config.json` (7 extra hardening patterns) — user data, not a defect.

**Silent fork-delta reversions found after the first cutover (fixed 2026-11-18, second pass):**
`webui/js/messages.js` had upstream's `fullSnapshot` (`messages[0]?.no === 0` → full window rebuild) back
and `cappedProcessGroupUpdate` promoted into the rebuild condition — both are the documented semi-reload
regression. `webui/index.js` had a dead `firstSnapshot` variable and had lost the fork's `return` shape in
`sendMessage`. `helpers/watchdog.py` had a real bug restored from upstream's shape: after a failed
`observer.schedule()` the observer is empty but `_scheduled_roots` still named the old set, so a later
refresh computing that same target early-returned with nothing scheduled — live reload dead for the whole
process. Now recorded from the roots that actually scheduled, with a regression test
(`test_failed_repass_does_not_leave_stale_scheduled_state`) that fails without the fix. Always diff a
resolved file against `git show 53606b8f:<path>` (the pre-merge working tree), not against `HEAD` — HEAD is
the committed v2.14 state and will show fork-minus-committed noise.

**Operational guards added after the port:** the merge silently armed `_a0_cleaner` (weekly deletion over
pip/npm/staging/profiles/screenshots/captures). Its scheduled task is `disabled` and
`usr/plugins/_a0_cleaner/config.json` pins `automatic: false`, so neither the timer nor the one-click clean
can delete unasked. The skills rules moved from the gitignored `usr/prompts/agent.system.skills.md` override
into the tracked `prompts/agent.system.skills.md` (rules block above `{{skills}}`), removing the shadowing
risk; verified live — the agent named the section when asked.

**Hazard found while porting:** running a spare daemon from a worktree whose `usr/` is a symlink makes that
daemon open the LIVE `a0_lcm`/`a0_mnemosyne` databases. Use a copied `usr` (`cp -a` to `/tmp`), never a
symlink. One probe greeting turn (session `3nROZpGD`, 2 rows) did land in the live LCM and was deleted;
Mnemosyne was unaffected.

## Memory stack status (as of 2026-11-10)

- `a0_lcm` enabled and live: `usr/plugins/a0_lcm/data/lcm.db` verbatim capture (72k+ messages, FTS),
  `lcm.dag.db` turn summary nodes (271), `data/checkpoints/` (127). Vector embeddings only cover ~0.6 % of
  history (`lcm_message_embedding` ≈ 288 rows) — semantic recall is effectively cold.
- `a0_mnemosyne` (curated memory), `a0_jev_memory_router` (prefetch off the prompt path) both enabled.

## Open / unverified

- Shutdown logs `Task was destroyed but it is pending` / `coroutine 'UpdateCheck._check_and_notify' was
  never awaited`: `extensions/python/user_message_ui/_10_update_check.py:79` creates that task from a
  hook that can run while the loop is closing. Pre-existing, unrelated to LCM/watchdog; harmless noise.
- Native stream that ends without `function_calls` can leave `kvps["step"]` on the generating row
  (`agent.py:2663` only pops it when the tool actually starts). Cosmetic; no repro captured.
- `lcm.dag.db` pre-fix overlap (measured, depth-0 only): **16 affected sessions**; their 141 depth-0 nodes
  hold 6 815 source refs for 1 935 distinct ids. **56** of those nodes re-cover at least one id already
  covered by an earlier node in the same session → **4 880 duplicated occurrences** (refs − distinct; the
  other 85 nodes in those sessions are clean). Every overlapping node id is < 354; every node from 354 on
  is overlap-free. Left in place — no dedupe/migration; they remain searchable via `nodes_fts` and counted
  in depth/status stats.
- Latest streaming verification: service-worker-blocked probes showed answer DOM growth on long prose, but only
  two sampled answer lengths (4,069 → 9,330 chars over 12 s); a separate numbered run showed 78 → 340 → 580 →
  700 chars over ~1.1 s. This proves visible growth, not consistently smooth streaming. Multi-turn and A→B→A
  recovery are **not verified**: one five-turn probe failed at turn 4; corrected marker probe failed turn 1, and
  chat-switch probes did not successfully switch selection. See `HANDOFF.md` pass 54; do not claim reliability.
- Upstream scroll (`overflow-anchor: none`) is back, so the reader-shift mechanism technically remains;
  no user confirmation after the revert.
- Scroll-position preservation while paging older rows (prepend) was not re-validated against the user's repro.
- Stale service-worker module serving: deleting the bundle + hard reload is the workaround, not a fix.
- `components.js` parsed-document cache measured no improvement — left in place, unproven.

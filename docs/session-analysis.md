# Session analysis (2026-10-21 → 2026-11-10)

Produced by six read-only subagents over a compressed transcript of the working session
(`~/.omp/agent/sessions/-tmp/2026-11-05…jsonl`, 110 MB, 52 389 records). Each section is one date window:
user asks, what changed, invariants learned, numbers. Current rules and state live in `CONTEXT.md`;
per-pass detail lives in `HANDOFF.md`.

## Oct 21–29 — bare-metal build and speed campaign

Oct 21-29 window: bare-metal Agent Zero fork (walodayeet/agent-zero) built and hardened — local runtime, /a0 and venv compat shims, portable installers, catalog compatibility, then an extended Hermes/OMP speed campaign: lazy chats, prompt caching, parallel+ordered tool execution, native tools, streaming cadence, cache-tail offload, turn metrics/journal. Docker tree kept byte-identical to upstream. Full report below.

- Still not OMP-fast: A0 request ~18k tokens vs OMP ~4k; OMP keeps near-total prefix cache at 300-400k, A0 only bounds the tool-result tail.
- `prepare_prompt` still formats the whole prompt each turn; no stable-prefix/long-retention cache optimizer shipped.
- Client render coalescing (one DOM update per animation frame) never implemented; browser adds 50-150ms visual lag.
- LiteLLM replacement inconclusive/null A/B; `a0_fast_transport` disabled, core wiring reverted.
- Journal is diagnostics only: kill/restart recovery drill inconclusive, no tool-result replay safety.
- Per-turn Jev hooks (`a0_typesafe_skill_router`, `a0_jev_memory_router`) last set disabled on live for speed — not Hermes parity; tools remain.
- `_memory` auto recall/memorize disabled in live `usr/plugins/_memory/config.json`; memory works only on demand.
- Curator-evolver port deferred/partial; Hermes `hermes-jev`/Nerve 16 `nerve_*` tools still unported; Bitwarden is partial.
- Launcher/native-install-repo contract work was declared out of scope then demanded ("do it now"); no authorized Launcher repo change recorded.
- WebUI-during-agent-work verified only once (4.75s turn, TTFT 4.18s) after repeated user complaints about thinking/response lag.
- Baseline suite noise: `test_defer_lifecycle` flaky (passes standalone); several embedding/optional-dep collection errors pre-exist.
- Native tools/parallel calls were invisible to the user until the final unit change; live verification after that is thin.
- Streaming cadence briefly regressed to 1 char/5ms (863ms mask cost per 24k chars); corrected to 12 chars/24ms, StateMonitor 50ms.
- Deleted chats can be resurrected from memory by the live process (`chat.json` rewritten) unless removal goes through the API.


## Oct 30–31 — native tool calling made permanent

Oct 30-31 window on /home/walos/G/work/agent-zero-native: native tool calling on Chat Completions was shipped, reverted once, then re-shipped and made permanent (A0_NATIVE_TOOLS=1). Work fixed the flat-vs-nested tool schema bug, prompt swap that blanked thinking/answer, context_doctor/native conflicts, reasoning-stream freeze (missing throttle), RepairableException tracebacks, tool-preview contaminating answers, streaming cadence/push payloads, log windowing + item-space paging, single answer bubble per turn, task auto-wake, and ported 15+ a0_* plugins. Window ends in a long repeated "Loop:" audit cycle: all suites green (~2492 core + plugin suites), service healthy, docker/ byte-identical to origin/main, no commits made.

- User was still repeating the "Loop: no bugs / no weird UI bugs" prompt at the last turn — i.e. acceptance not granted; treat remaining reports as unresolved.
- `neuralmind` plugin: `tree_sitter` not installed → graphgen/type-verifier tests skipped via importorskip; `test_performance_1k_nodes` fails 5.20 s vs 5.0 s budget (machine-marginal).
- `tests/test_defer_lifecycle.py` fails intermittently (weakref/GC timing) — reproduced at HEAD too, labelled pre-existing.
- Three earlier user complaints never conclusively closed: "EXTRAS" model call label (assistant asked user, then work moved on unattended), the mid-turn commentary block styling, and perceived streaming lag on return-to-tab (measured fixes shipped, final user confirmation absent).
- Backlog remaining/undecided: `a0_visual_learn` (sandbox tier decision — declarative vs sandboxed iframe), profile-bound models enabled but no profile→model map set, `a0_cache_optimizer`/`a0_fast_transport`/`a0_bitwarden_secrets` still disabled, B-items beyond B14 not started.
- `usr/durable-rules.md` capture can only be validated with real user imperatives; probe sentences contaminate every chat, so this file must be checked/reverted before any A0 benchmarking.
- Nothing committed: ~hundreds of dirty files vs HEAD in the checkout; `git checkout HEAD -- <file>` destroys this work (it did twice this window).


## Nov 1–2 — API hardening, plugin platform, v2.15 port

Nov 1-2 window: API context-id alias hardening, plugin-platform revamp (purpose-aware utility routing, StatusStep, WebUI seams), Hermes-inspired UI plugins, v2.15 upstream port, then latency + chat-grouping fixes.

- Provider TTFT at 149K remains 4.6–6.2s per call; user still compares against omp at 800K — only A0-side overhead was fixed (~1.4s→0.35s).
- Chat-group ordering in `Learning-Vix Plugin` was fixed and verified for reload + new turns, but the first windowed group still shows no response (its answer is on an older history page) — user's exact case not re-proven after windowing.
- v2.15 port is uncommitted: live tree cut over, merge lives in `a0-port` worktree; 26→0 conflicts resolved by hand, merged suite reached 3228 passed but the port was never committed or diff-reviewed as a whole.
- Test-run leak: plugin tests executed against symlinked `usr/` created ~14 turn-journal-only chat dirs in live `usr/chats` at 17:26; one `shared` dir was deleted during cleanup — legitimacy unverified.
- LCM: 2832 purged sessions unrecovered; only two compacted chats have verified pre-compaction backups, not restored into the WebUI.
- In-flight turns were killed twice by deploy restarts (incl. user chat `EKgLnhKL`); answers lost, journal only shows `turn_resumed`.
- Plugin Doctor remains static-only ("limited static checks; runtime unverified"); job cancellation removed for safety, so no in-UI way to cancel jobs.
- Queue/message editing unimplemented; draft recovery implemented but its HTTP-failure path was never exercised in-browser.
- `tests/test_defer_lifecycle.py` is order-dependent/GC-flaky (passes 3/3 in isolation).
- Superseded/error visibility: user asked why a stopped turn reads `Superseded` with no visible error; relabeling was turn-scoped but error text surfacing was not fully resolved.


## Nov 3–6 — compaction, WebUI load, memory stack, sidebar port

Nov 3-6 window on A0 fork: compaction no longer wipes history; WebUI load/bundle/log-cache speedups; plain-answer double-call fixed; second instance :5001 + Cloudflare/Proxmox public domains; memory stack (Mnemosyne distill/recall, LCM, Jev router) reworked; per-agent system-prompt cache, prompt/tool-doc compaction, secrets unmasking; plugin capability gate + 13 plugin-platform features; file browser widened to host root; Hermes-desktop-style sidebar port (projects scope, pinned, date buckets, tabs, row actions, drag-drop, shortcuts, palette, resize); subagent unified onto subordinate lifecycle.

- Digest ends mid-sentence inside the final "direction" answer (`child Agent A1 \`LIVE-CHE…`) — scroll fix and subagent answer never confirmed by user.
- Scroll flicker fix proven only by synthetic filler test + `scrollToBottom` follow; no full live streaming-scroll validation recorded.
- Deferred HERMES-DESKTOP-PORT slices: 012E cron missed-run policy, 012F worktrees, 012G preview sandbox, 012H row preview ("Missed-run policy absent … defer", "Worktrees: no. Preview sandbox: skip", "Skip 012H now").
- Full suite green at 3392 (Nov 5) / 3388 / 3386; Nov 6 plugin+scroll edits verified only with scoped runs (a0_subagents, a0_delegate, task_runtime, node tests) — no full-suite run after the last edits.
- Task sidebar gap: finished `kind="subordinate"` jobs are dropped on collect, so `/api/plugins/a0_task_dashboard/...` returned empty after a successful child run.
- Cross-chat `list` leak fixed at store/API level and unit-tested; tool-level proof only via docs/tests, not a two-chat live turn.
- `roles.md`/`inheritance.md` do not exist for pre-existing or Hermes-imported child chats; created only on spawn or first save.
- `a0_delegate` prompt/schema still contain `call_subordinate`; hidden only by `_tool_access` block + `usr/prompts` stub — removing either resurfaces the tool.
- `usr/plugins/_tool_access/` is a config-only directory without `plugin.yaml`; plugin discovery behavior for it unverified.
- Disabled-by-toggle plugins left in place: `plugins/_sidebar_folders/.toggle-0`, `usr/plugins/a0_superordinates/.toggle-0`; `_pin_to_top` re-enabled. Reversible but drift-prone.
- `:5001` mobile instance last full sync was Nov 4; all Nov 5-6 work landed only in the `:5000` tree — clone is stale.
- Restart race (unit active, :5000 never binds after Housekeeping) reproduced twice; only workaround found (second restart), root cause unknown.
- `:5000` auth state churned (disabled, then user re-added `AUTH_LOGIN=walos`); `ALLOWED_ORIGINS=https://a0-me.terahonyx.space` required for CSRF/WS on the public domain.
- 20 A0-local chats have no `hermes_session_id`, so "No project" = 144 vs Hermes 124 — intentional but confuses count comparisons.


## Nov 7–8 — tabs, mobile, connector streaming, bug passes

Session E (Nov 7-8) is a UI/perf/bug-hunt window on the A0 fork: workspace tabs + new a0_split_view plugin, mobile app analysis, iOS Workspace cold-boot fix (preload narrowing), splash load-time fix, sidebar search ported into a0_nested_projects, connector streaming (update-space reemit), render-cache element reuse, scroll-teleport causes, and ~25 sequential 'find 10 more bugs' passes through notifications, log, queue, projects/lazy-chat hydration, API input handling and helpers.

- Message-body search only matches chats resident in the process, so in practice it searches titles (assistant's own stated limitation).
- Scroll: paging no longer teleports to 0, but drift 0–215px on variable-height chats remains, and the −1404px jump at answer completion is attributed to `replaceChildren`'s native reset (unfixed).
- Residual pre-LLM costs: `IncludeWorkdirExtras` 971ms signature walk, `BrowserContextExtras` 151–200ms.
- TTFT outliers (up to 52s at 97% cache) attributed to upstream/provider queueing at CLIPProxy :20301; not fixed server-side.
- Prompts reached 121k–231k tokens with `cached_tokens: 0` against a 120k cap; cap bypass added, but cache-miss cause at those sizes unresolved.
- Last pass (24th) ended mid-investigation in `helpers/localization.py`; the final repeated "find 10 more bugs and fix" prompts got no assistant turn in the digest.
- Working tree remains uncommitted (~600 dirty files); several diffs (agent.py, extensions.js, messages.js, ws_connector.py) mix this window's work with pre-existing session work.
- Verification tallies quoted in-window: 3,392 passed (preload turn), 3,409 passed, 3,522 passed (pass 24), 0 page errors after restarts.


## Nov 9 — scroll revert, boot repair, tree state, perf, compaction

Nov 9 window of the A0 fork session: ~34 adversarial passes. Three arcs: (a) bug-hunt passes 25–26 hardening queue/history/jet/chat-load plus AgentContext.resolve + boot watchdog (suite 3522→3560); (b) prompt-build latency pass 27 (3.2–7.0s→2.0–3.6s first iteration, Jev moved off prompt path); (c) five failed scroll attempts, then a full revert of scroll files to origin/main after user fury, which broke boot (tasks-store 404 + poll TypeError) and destroyed uncommitted work — messages.js recovered verbatim from an omp session artifact; finally chat-tree default-collapsed via plugin auto-expand deletion + v3 key migration, JSONL decision log, progressive sidebar mounting (first rows 2.3–4.0s→516ms). Suite ends 3598 passed, 0 failed. Scroll teleport remains unconfirmed fixed for the user; stale SW module serving unaddressed.

- Sidebar chat rows are rendered by plugin `a0_nested_projects.sidebarRows()`; `chats-list.html` is only the fallback when no list-view plugin registers.
- `toggleChildren` (chevron) must be the ONLY writer of `expandedParents`; auto-expansion anywhere reopens lists after every refresh.
- Persisted expansion: key `a0:chat-tree-expanded:v3`; migrate only explicit `false` — a `true` is ambiguous (plugin-written), a collapse is a user decision.
- Never mutate a reactive object map in place for tree state; stale-object reactivity silently ignored writes until state became scalar.
- `isAtTail()` is window-model state and stays true once the whole block loads; `_messageWindowFollowTail` clears only on wheel/touch/key, so scrollbar drags look "at tail".
- Upstream `#chat-history` uses `overflow-anchor: none`; with it off, any height change above the viewport slides the reader (the teleport).
- `content-visibility: auto` + `contain-intrinsic-size: auto 160px` swaps estimates for real heights → constant above-viewport churn.
- `git checkout HEAD -- <file>` on this tree is destructive: ~600 dirty files, and it killed messages.js, index.js, state_snapshot.py, chats-store.js work repeatedly.
- Recovery source for destroyed uncommitted files: omp session artifacts `~/.omp/agent/sessions/**/url-search/*.js`, not git (ext4, no snapshots, no stash copies).
- `POST /api/message` takes `text`; sending `message` silently ran an empty turn (empty row + generic greeting).
- Chat deletion mid-turn resurrects via two writers: `save_tmp_chat` and `turn_journal.append` (folder mkdir); both need the chat-exists/unregistered guard.
- `a0_lcm` `usr/plugins/a0_lcm/data/lcm.db` (session rows) is the only practical archive for rebuilding a deleted chat.json.
- Boot can stall after Housekeeping with no listener; `helpers/boot_watchdog.py` converts that into exit 70 so systemd restarts.
- Service worker bundle serves cached module bodies; the same URL can execute old code even after server edits — needs cache clear or two reloads; bundle entries may be 3-byte sentinels.
- `browser tab.run` callbacks are fully serialized: no closures over outer JS vars, and page globals are invisible (isolated world).
- Server snapshot contract: `A0_LOG_WINDOW` tail limit, `log_start`/`log_version` item-space cursors, `log_from > 0` must return empty logs; client pages older rows with `log_from`.
- `A0_COMPACT_TOOLS=1` with `A0_COMPACT_TOOLS_LIMIT=600` truncates every tool prompt doc unless exempt; unit exempts response,code_execution_tool,parallel,task,subagent.
- E2E via curl: login POST → cookie, `/api/csrf_token` token, then `X-CSRF-Token`; protected handlers need session auth, not CSRF.
- Module-graph 404s (e.g. tasks-store) blank the whole page: UI shows splash forever, no visible error.
- Repository tests encode contracts; reverting behavior breaks suites (`test_webui_chat_deletion`, `test_parallel_tool`) — update tests only with an explicit product decision.
- Canonical suite is `pytest tests usr/plugins/a0_auto_compact/tests usr/plugins/a0_jev_memory_router/tests`; `plugins/` is outside it and had pre-existing failures.

- Scroll teleport: final state is pure upstream (`overflow-anchor: none`), so the reported teleport mechanism is still present; no user confirmation after revert.
- Scroll paging: 60→300/340 item paging verified, but scroll position preservation while prepending was never validated against the user's repro.
- Tree flicker "closes then opens": default-collapsed and persistence verified, but the close→open sequence itself was not re-observed post-fix.
- 13 parents stayed expanded in several probes with an empty store; explanation (plugin auto-expand) came later than the measurements — earlier probe numbers should be treated as contaminated.
- Stale SW modules: page executed an old `chats-store.js` (21805 bytes from cache) despite network having the new one; network-first-for-scripts change was reverted with sw.js.
- Boot hang after Housekeeping: cause unknown; watchdog fires but the underlying lock/source was never identified; SIGQUIT killed the process (no faulthandler).
- Jev now injects memories at iteration 1, i.e. after the first answer; quality effect unmeasured, and keep-alive was reverted after HTTPError.
- `loaded_skills` removal from the prompt fingerprint: verified by code reading (`_13_skills_prompt` reads catalog), not by live prompt diff.
- `nest_asyncio` defeats `asyncio.wait_for`, so the Jev budget is now non-blocking rather than time-boxed; timeout path untested.
- `_context_doctor` accept_plain change and the `_goal` test-fixture fix: green tests, but the chat-behaviour change (JSON-without-action) not live-verified.
- `process_plugin/parallel` prompt and `Delegation.execute` sync path restored to satisfy tests; background-delegation behaviour trade-off acknowledged, not tested live.
- Workdir TTL extension `_80_invalidate_workdir_tree.py` present but its invalidation was only exercised via scrape counts, never a mutating-tool turn.
- `components.js` parsed-document cache added; measured no improvement and was not removed or re-measured.
- Uncommitted recovery remains partial: only `messages.js` was recovered; index.js/state_snapshot/chats-store hunks were re-derived from tests.


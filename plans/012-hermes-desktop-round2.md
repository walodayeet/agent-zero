# 012 — Hermes Desktop round 2 backlog (bounded slices)

**Status:** backlog, not one plan. Execute slices independently after 007–011.
Each slice below names its files, the smallest change, and the proof required. Do not
combine slices in one edit; each is user-visible and independently reversible.

## A. Right panes per chat

**Evidence:** the right canvas is a real tabbed surface host
(`webui/components/canvas/right-canvas.html`, `right-canvas-store.js`) and already
persists `isOpen`, `activeSurfaceId`, width, and surface modes, but globally — switching
chats keeps the old pane. Hermes keeps preview/files/review/terminal panes attached to
the task.

**Slice:** add a `chat_canvas_state` map in the workspace-tabs/plugin state keyed by
`ctxid`; on chat selection, save the canvas `{isOpen, activeSurfaceId, width}` and
restore the new chat's map. Keep a single global default for chats with no entry.
Files: plugin store only; no core edits. **Proof:** open canvas on chat A, switch to B,
canvas closes or restores B's state, switch back, A's pane returns.

## B. Profiles as sidebar sections

**Evidence:** snapshot adds `agent_profile` and `agent_profile_label` per context
(`helpers/state_snapshot.py:126-151`); no sidebar grouping uses them.

**Slice:** extend plan 008's grouping with `profile`, rendering one group per profile
label, ordered by name. Header count + running dot per group. No profile switching.
**Proof:** two profiles with chats render two sections with correct counts; a third
profile with no chats still shows a zero-count header (Hermes behavior).

## C. Attention and unread surfaces

**Evidence:** notification toasts exist (`webui/components/notifications/`), but no
per-chat unread state before 007. Chat finishing in the background does not flash the
window title or tab.

**Slice:** on `unread` flag set (chat finished while not selected), update
`document.title` with a count, add a title favicon dot (optional canvas overlay), and
clear on selection. Respect `document.hidden`; do not add sound. **Proof:** send a turn
in a background chat, observe `document.title` count and the sidebar dot, open it,
observe both clear.

## D. Delegation routing for `a0_subagents`

**Evidence:** `usr/plugins/a0_subagents` spawns with `profile` only; no model route or
mode picker. Hermes exposes delegation routing (mode, model routes, profile routes).

**Slice:** add spawn options `model` and `profile` with precedence `explicit > route >
inherit`; a small settings table `{mode: "off"|"model"|"profile", routes:{...}}` stored
in `usr/state/subagents.json` metadata; tool schema documents it. No UI in v1 beyond
settings JSON; add a settings section later. **Proof:** spawn with a model override,
read the child's context model, and show the fallback to parent when the route is
absent.

## E. Cron stop + missed-run policy

**Evidence:** `plugins/_scheduler` owns task CRUD and cancel APIs; no missed-run policy
(modeled on Hermes: skip / run once / ask). Check the scheduler store/API before
starting; do not duplicate the existing cancel path.

**Slice:** per-task `missed_run: "skip"|"once"|"ask"` (default `skip`) evaluated in the
scheduler reload path; "Stop" already exists — wire it into the task row menu with a
confirm. **Proof:** simulate a missed schedule (stop service past due time), restart,
observe the chosen policy; cancel a running task and verify no further runs.

## F. Project worktrees / branches

**Evidence:** projects have `git_url` and instruction files, no worktree concept. This
is the largest slice; only start if the user needs isolated branches per chat.

**Slice:** project extended data `worktrees: [{path, branch}]`; a project menu action
"New worktree" that runs `git worktree add` via a plugin API with a validated repo path;
chat rows show a branch label. No automatic branch switching. **Proof:** create a
worktree in a temp repo, chat uses its path, delete it; no live repo mutation in tests.

## G. Preview/iframe capability sandbox

**Evidence:** the capability gate (`helpers/plugin_capabilities.py`) is consent+audit;
WebUI plugin HTML runs same-origin. A preview surface that executes page JS needs a
declared capability + origin consent, like Hermes's `preview.executeJavaScript`.

**Slice:** add a `webui.preview.execute` capability and a preview surface that only
runs JS after per-origin consent stored in `usr/state/preview_consent.json`; default
deny; audit every run. Do not embed arbitrary remote pages in a same-origin iframe.
**Proof:** deny path returns a consent prompt with no execution; grant path executes a
trivial script and writes one audit row; revoke restores denial.

## H. Session row metadata (inbox style)

**Evidence:** contexts have no preview text, tokens, or cost. Any preview requires a
server field.

**Slice:** add `last_message_preview` (first ~120 chars of the last user/assistant
message) to `AgentContext.output()` in the snapshot only, with a size cap and no
secrets; then add an "Inbox style" option to plan 008 rendering `title / preview /
project · time`. **Proof:** preview matches the last message, is capped, and does not
include tool output; verify on a lazy chat after load.


## I. Per-chat appearance

**Evidence:** plan 007's menu deliberately omits Appearance because A0 has project color,
not per-chat color. The flags file (007) already gives a per-chat record and API.

**Slice:** add `color` (and optional `icon`) to the `chat_flags.json` entry, validate a
short hex or token name, render it on the row's color ball instead of the project color
when present, and add an "Appearance" submenu (preset swatches + Reset). **Proof:** set
a color, reload, row shows it; reset restores project color; API rejects invalid values.

## J. Branch from the row menu

**Evidence:** branching currently exists only per message:
`plugins/_chat_branching/api/branch_chat.py` takes `{context, log_no}` and trims history
to that point (`:93-127`). There is no row action.

**Slice:** add a row action that opens the chat and invokes the existing per-message
branch flow at the last log item, or (simpler, less surprising) "Branch chat…" opens the
chat and shows a toast asking to use a message's branch button. Do not invent a
second branch API. **Proof:** branch a test chat from its last item, verify the new
context id and parent history length; delete the test branch afterwards.

## Implementation status (2026-11-06)

**B** profile grouping is shipped inside plan 008 (Grouping → Profile).

Done: **A** per-chat canvas memory (`usr/plugins/a0_canvas_memory`, 15 tests; live
open/switch/restore verified, then deferred to Workspace Tabs as the single canvas owner
when both are enabled), **C** attention (`usr/plugins/a0_attention`, 9 tests;
title `(1) Agent Zero` + favicon data URL while unread, restored at zero; clearing is selection-transition only, so marking the selected chat unread stays unread), **D**
delegation routing (`a0_subagents/helpers/routing.py`, 25 new tests; model/profile
precedence and atomic state), **I** per-chat color/icon (flags schema validated,
appearance modal, row override; live save showed flag `#e08a3c` and computed ball
color), **J** Branch row item is the documented guidance path (real branch needs a
`log_no` that the browser cannot obtain; no fake branch).

Still pending: **E** cron stop/missed-run policy, **F** project worktrees, **G**
preview JS capability sandbox, **H** row preview text. These touch the scheduler,
git mutation, a security boundary, or the lazy-chat index; each needs its own
verified pass rather than a rushed shared edit.

## Latest Hermes reference (updated checkout 90d6b98fd8, 2026-11-05)

Hermes was fast-forwarded from `7020ea3e96` to `90d6b98fd8` before this review.
The remaining slices map to these current files:

- **E cron catch-up**: `apps/desktop/src/app/cron/catch-up-field.tsx`,
  `run-control.ts` (`CatchUpChoice = default|run|skip`, stored as
  `catch_up_missed: boolean|null`; `null` falls back to `cron.catch_up_missed` for
  recurring jobs and skips one-shots), plus Stop/last-cancel-reason in
  `jobRunLive`/`jobLastCancelReason`. A0's scheduler needs its own equivalent field;
  do not copy Hermes' gateway schema.
- **F worktrees**: `app/chat/sidebar/projects/worktree-dialog.tsx`,
  `base-branch-picker.tsx`, and `store/projects.ts` (`startWorkInRepo`,
  `listBaseBranches`, `switchBranchInRepo`). The dialog supports new branch, existing
  branch conversion, and a base-branch combobox; A0 has no git worktree backend yet.
- **G preview consent**: `app/contrib/plugin-preview-consent-dialog.tsx` and
  `app/contrib/controller.tsx` (app-owned answer to
  `ctx.preview.executeJavaScript`). A0's `webui.inject` capability gate is the
  equivalent seam; a preview surface must add a per-origin consent record before
  executing page JS.
- **H row preview**: sessions carry a `preview` string; row meta is
  `['preview','updated']` in `store/interface-mode.ts`, and cards render it. A0's
  `AgentContext.output()`/lazy index only has timestamps, so this needs a capped
  server-side preview persisted in the chat index before the UI can show it.

Latest sidebar changes since the previous read were accessibility/owner fixes
(`SESSIONS_FOCUS_VISIBLE`, aria-expanded, gateway-owned new-session handlers), not
flow changes; the ported Sessions/Projects + date-bucket behavior still matches.

## K. Drag files/images onto another chat

Shipped as `usr/plugins/a0_chat_drop` (2 seams: `initFw_end`,
`chat_row_rendered`). A capture-phase document listener resolves the drop target from
a sidebar chat row (`data-a0-drop-chat` / Alpine `$data(row).context.id`) or a workspace
tab (`data-tab-id` → workspace store). External file drags stop before the global
attachment store sees them, highlight the target, switch the chat/tab, clear the old
composer, and attach the dropped files to the target chat. Verified live by dropping a
synthetic `DataTransfer` file onto a chat row and a tab: selection/active tab changed and
`chatAttachments.attachments` held the file; then cleared.

Known limitation: OS file/image drops only; dragging a message/URL between chats is not
attached because A0's attachment API takes `File` objects, not arbitrary dragged text.

### K follow-up: links/images/text, and sidebar shell

`a0_chat_drop` now accepts non-file drags too: `text/uri-list`, `<img src>` from
`text/html`, or plain text. Same-origin URLs are fetched with cookies and wrapped as a
`File`; external URLs become a small `.url` text attachment (never fetched, avoiding
credential-bearing requests); plain text becomes a `.txt` attachment. Verified with a
synthetic plain-text drop (`.txt` attached to the target chat).

`a0_sidebar_resize` adds a persisted 6px drag handle (220–560px, double-click reset to
300) and fixes the hidden margin via `--sidebar-width` so a widened sidebar cannot
leave a strip visible when collapsed.

### K security follow-up

URL drops only fetch same-origin paths on the attachment/file allowlist
(`/api/image_get`, `/api/download_work_dir_file`, `/api/api_files_get`, `/public/`,
`/plugins/`, `/usr/plugins/`). Everything else, including arbitrary `/api/...` paths,
is attached as a small `.url` text file without a credentialed fetch. Live: dropping
`/api/health` produced `dropped-link-….url` (38 bytes), not the authenticated response.

### Subagent feature parity + scroll latch

`subagent` now wraps `a0_delegate.CallSubordinate` (real Agent(child), task-runtime
subordinate job, wait/background, context continuation, attachments, model/preset,
skills/tool policy, max turns, output schema). It pre-creates/registers the child and
writes inheritance/roles before the first turn. Live direct test: child Agent 1,
background `task-5683650e` kind subordinate, result `PING`, inheritance/roles blocks
correct. Task tool treats `subagent` as wait-aware.

Scroll: `_messageWindowPinnedUp` latch (wheel up / ArrowUp / PageUp / Home / older
scroll) blocks tail-following in render/resize/jump-to-tail; cleared at tail, jump to
tail, and chat reset. `Scroller` now maintains `wasAtBottom` from a single scroll
listener per element, so `reApplyScroll()` no longer snaps after a user scrolls up.
Core `messages.js`/`scroller.js` are network-first in the service worker.

# Hermes Desktop → A0 port: ordered plan set

Produced from a read-only audit of A0 (`branch windows`, HEAD `d02b396e`, large
uncommitted working tree) and Hermes Desktop sources under
`~/.hermes/hermes-agent/apps/desktop`. Plans 007–011 are implemented; plan 012 has A/B/C/D/I/J done and E/F/G/H pending.

Execution order is by daily usefulness, not by Hermes menu order. Each plan is
self-contained for an executor with no context from the planning session.

| # | Plan | User value | Depends on |
|---|---|---|---|
| 007 | [Chat row actions + scoped-sidebar fixes](007-chat-row-actions-and-scope-fixes.md) — **implemented** | Pin, unread, copy, export, move, archive, delete, open in tab/window; fixes invisible new chats and broken recency order | — |
| 008 | [Sessions view controls](008-session-view-controls.md) — **implemented** | Sessions/Projects switch, pinned section, Hermes date separators, all chats visible inside a project, filters/order/archived | 007 |
| 009 | [Global keyboard shortcuts](009-keyboard-shortcuts.md) — **implemented** | One registry + help sheet; navigation/actions without the mouse | 007/008 for action targets |
| 010 | [Command palette actions](010-command-palette-actions.md) — **implemented** | Every chat/project/view action and navigation target reachable by typing | 007/008 |
| 011 | [Workspace tabs](011-workspace-tabs.md) — **implemented** | Named tabs restoring chat + layout; real parallel work stays in browser tabs | 007, 008 |
| 012 | [Round 2 backlog](012-hermes-desktop-round2.md) — **A/B/C/D/I/J done** | Right panes per chat, profile sections (grouping), attention, delegation routing, cron policy, worktrees, preview sandbox, row preview | 007–011 |

## Audit findings (verified, not fixed here)

| # | Finding | Evidence | Impact |
|---|---|---|---|
| 1 | Scoped "New Chat" ignores the active project | `webui/components/sidebar/chats/chats-list.html:17` calls `newChat()`; `api/chat_create.py:26-36` inherits the selected chat's project | New chat disappears from the scoped list |
| 2 | Scoped list "last active" order never applies | `projects-scope-store.js:51` subtracts ISO strings from `AgentContext.output()` (`agent.py:286-300`) → `NaN` | Rows stay in `created_at` order |
| 3 | No archive/unread model | `grep -rn "unread\|archived"` finds only notification toasts | Hermes row menu items cannot work without new state |
| 4 | Pin plugin is disabled but safe to re-enable | `plugins/_pin_to_top/.toggle-0`; its extension dirs are only `initFw_end` + `sidebar-row-actions-menu`; no list view | Pins/filter-sort are lost for no reason |
| 5 | Two presentations compete for the chat list | `_sidebar_folders` and `a0_nested_projects` both register `sidebar-chats-list-view` (`sidebar-folders-store.js:52`, `projects-scope-store.js:92`); `sidebar.hasListView` hides the core list if any register `hasView()` | Folders plugin stays disabled; its search/filter logic is stranded |
| 6 | Keyboard handling is component-local | `webui/js/shortcuts.js` binds nothing; handlers live in composer/modals/messages | No global actions, no help, no conflict detection |
| 7 | Palette has five static actions | `a0_command_palette/webui/command-palette.js:211-292` | No per-chat or project actions |
| 8 | Right canvas is global, not per chat | `right-canvas-store.js:554-620` persists one state | Panes do not follow the task |
| 9 | Tabs are browser-level only | `?ctxid=` support at `chats-store.js:41-52`; no in-app tab strip | Layouts cannot be saved per workspace |
| 10 | Profiles are metadata only | `helpers/state_snapshot.py:126-151` sets `agent_profile(_label)`; no sidebar grouping | Cannot separate personal/work/bot sessions |

## Decisions recorded here

- **Row actions are plugin work**, not core edits: the `sidebar-row-actions-menu` seam
  is the intended extension point (`webui/components/sidebar/left-sidebar.html:39-42`).
- **Reuse `_pin_to_top`** instead of reimplementing pin state; its store and API already
  exist and its `sortItems` is the canonical order.
- **Do not re-enable `_sidebar_folders`** while the project-scope view owns the list.
  Fold its search/filter ideas into 008; a later architecture slice can expose one
  shared row pipeline (see architecture report).
- **Archive/unread live in plugin state**, never in chat message content. Prune by
  chat-file existence.
- **Workspace tabs are single-pane**; true split transcripts require a renderer
  refactor and are explicitly out of scope.
- **Browser tabs are a feature, not a workaround**: `/?ctxid=` already gives full
  independent instances and is the supported path for parallel work.

## Environment / verification baseline

```bash
cd /home/walos/G/work/agent-zero-native
.venv/bin/python -m pytest tests -q --ignore=tests/test_cache_optimizer_prompt_integration.py
.venv/bin/python -m pytest usr/plugins/a0_nested_projects/tests usr/plugins/a0_subagents/tests -q
```

Live surface: `http://127.0.0.1:5000` (systemd user unit `agent-zero.service`). Every
plan's acceptance must be exercised in the browser; unit tests alone do not count.

## Verification snapshot (2026-11-06)

- Node suites: attention 9, canvas memory 15, command actions 26, workspace tabs 13,
  project view 21, shortcuts 9 — all pass.
- Python suites: chat actions + nested projects + subagents **57 passed**; related core
  `test_chat_create.py` / `test_chat_import_export.py` 2 passed.
- Conformance: all seven plugins `ok`.
- Live WebUI (two independent verification agents): view menu 6/6 PASS, actions 7/7
  PASS — Date grouping counts 2+10+4=16, Name ordering, Show→Project metadata 16→32,
  palette executes Sessions view options, row menu shows all 10 new actions, Appearance
  modal 9 swatches without writing flags, Branch guidance toast creates no chat, `?`
  sheet 9 rows, workspace strip matches store, attention title clean at zero.
- Live spot checks by the parent: multiple tabs (empty-tab bind, switch, close-last
  refusal, reload persistence), per-tab canvas restore, per-chat canvas memory,
  appearance save (`#e08a3c`), unread filter 16→1, archive hide/show, mark-all-read,
  attention `(1) Agent Zero` + favicon, and marking the selected chat unread surviving
  a 6 s poll.

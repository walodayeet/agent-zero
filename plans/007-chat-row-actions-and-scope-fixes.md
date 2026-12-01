# 007 — Chat row actions + scoped-sidebar correctness

**Status:** ready to execute. **Priority:** 1 of the Hermes Desktop port set.
**Executor:** no context from the planning session; everything needed is below.

## Goal

Give every chat row the Hermes-style overflow menu and fix the three defects in the
current project-scoped sidebar that make the menu and scope behave incorrectly.

Outcome: right-clicking `…` on a chat in the scoped list offers Open in new tab,
New window, Rename, Pin/Unpin, Mark unread/read, Copy ID, Export, Move to project,
Archive, Delete — each working against the live server, with the list updating
immediately.

## Current state (verified)

- Row overflow menu is a core seam. `webui/components/sidebar/left-sidebar.html:39-42`
  renders `<x-extension id="sidebar-row-actions-menu">` inside `.sidebar-row-actions-menu`.
  Existing providers: `plugins/_pin_to_top/extensions/webui/sidebar-row-actions-menu/pin-to-top.html`
  and `plugins/_chat_naming/extensions/webui/sidebar-row-actions-menu/rename.html`.
- `_pin_to_top` is disabled by `plugins/_pin_to_top/.toggle-0`. It provides a working
  pin store/API (`plugins/_pin_to_top/webui/pin-to-top-store.js`,
  `api/get_pins.py`, `api/toggle_pin.py`) and **does not register a competing list view** —
  its extension dirs are only `initFw_end` and `sidebar-row-actions-menu`. It is safe to
  re-enable.
- `plugins/_sidebar_folders` and `usr/plugins/a0_superordinates` are also disabled;
  those two DO register competing `sidebar-chats-list-view` presentations. Do not
  re-enable them for this plan.
- Scoped list renders core rows via `usr/plugins/a0_nested_projects/extensions/webui/sidebar-chats-list-view/projects-scope.html`
  and the `projectScope` store in `usr/plugins/a0_nested_projects/webui/projects-scope-store.js`.
- New Chat header button is core: `webui/components/sidebar/chats/chats-list.html:17`
  calls `$store.chats.newChat()` **with no project**. Server-side
  `api/chat_create.py:26-36` then inherits the selected chat's project or none, so a
  chat created while scoped to `Work` can land outside `Work` and disappear.
- `projectScope.chats()` sorts with
  `.sort((a, b) => (b.last_message || b.created_at || 0) - (a.last_message || a.created_at || 0))`
  (`projects-scope-store.js:51`), but both fields are ISO strings from
  `AgentContext.output()` (`agent.py:286-300`). String subtraction is `NaN`; the
  "last active" order never applies.
- Chat deletion already exists and is optimistic: `chatsStore.killChat`
  (`webui/components/sidebar/chats/chats-store.js:183`) and the confirm helper
  `$confirmClick` used by the core row.
- Export already exists: `chatsStore.saveChat(ctxid)` (`chats-store.js:320-334`).
- Move to project is server-supported: `api/projects.py:29-30` action `activate`
  accepts `context_id` + `name`; `helpers/projects.py:448-469` persists the chat.
  Deactivate with action `deactivate`.
- Rename is owned by `_chat_naming` (`/plugins/_chat_naming/chat_name`, menu item
  above). Reuse it; do not add a second rename path.
- No per-chat archive/unread state exists anywhere (`grep -rn "unread|archived"`
  finds only notification toasts). Add a small state file + API.
- Lazy chats: APIs must use `ApiHandler.use_context` (already hydrates via
  `helpers/context_utils.use_context`), not `AgentContext.get`.

## Workstream A — scope correctness (do first)

### A1. Scoped New Chat

In `projects-scope-store.js`, add an idempotent `bindNewChat()` / `unbindNewChat()`:

```js
bindNewChat() {
  if (this._newChatHandler) return;
  this._newChatHandler = (event) => {
    if (!event.target.closest?.("#newChat")) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    this.newChat();
  };
  document.addEventListener("click", this._newChatHandler, true);
},
unbindNewChat() {
  if (!this._newChatHandler) return;
  document.removeEventListener("click", this._newChatHandler, true);
  this._newChatHandler = null;
},
```

Call `bindNewChat()` from `init()`, `unbindNewChat()` from `cleanup()`; also call
`unbindNewChat()` in the view's `x-destroy`. The capture phase runs before Alpine's
bubble handler, and `stopImmediatePropagation` prevents a second chat.

Also add a boot guard so a remount does not stack timers:

```js
if (this._booted) return;
this._booted = true;
```

`newChat()` already defaults `projectName` to the active scope
(`projects-scope-store.js:83-87`), including `__no_project__` → `""`.

### A2. Date comparator

Replace the comparator with:

```js
const ts = (c) => Date.parse(c.last_message || c.created_at || "") || 0;
.sort((a, b) => ts(b) - ts(a));
```

Do the same for any other timestamp comparison added later.

### A3. First-paint hydration

Reproduce first: load the UI, hard-reload while `a0ProjectScope=Work`, and read
`$store.projectScope.rows`, `projects()`, and the DOM `.a0-scope-project` count before
the 5 s refresh tick. If `rows` is populated but the row list is empty, the problem is
render timing, not data: add `x-init="…; await $nextTick()"` or wrap the root rows in
`<template x-if="$store.projectScope._loaded">`, setting `_loaded = true` after the
first successful `load()`. Do not add a speculative timer.

## Workstream B — new plugin `usr/plugins/a0_chat_actions`

Plugin-only, toggleable. `plugin.yaml`:

```yaml
name: a0_chat_actions
title: Chat Actions
description: Hermes-style chat row actions (open, pin, unread, export, move, archive).
version: 0.1.0
settings_sections: []
per_project_config: false
per_agent_config: false
capabilities: []
```

### B1. Flags state (`helpers/flags.py` + `api/flags.py`)

State file `usr/state/chat_flags.json`:

```json
{ "<ctxid>": { "archived": false, "unread": false, "updated_at": 1730000000 } }
```

- Use `helpers.files.get_abs_path` / `read_file` / `write_file` (see
  `usr/plugins/a0_subagents/helpers/store.py` for the pattern), write via a temp file
  + `os.replace` for atomicity, and prune entries whose chat file is gone
  (`files.get_abs_path("usr","chats",ctxid,"chat.json")`) on read.
- `api/flags.py` (route `/api/plugins/a0_chat_actions/flags`) actions:
  - `list` → `{ok:true, flags:{...}}`
  - `set` → `{context, archived?: bool, unread?: bool}` → `{ok:true, flags:{...}}`
  - `mark_all_read` → `{contexts: [ids]}` → clears `unread` for those ids
- Never touch chat JSON or message content.

### B2. WebUI menu items

Add `extensions/webui/sidebar-row-actions-menu/*.html` items. Each item must:
- read `$store.sidebar.rowMenuOpenId` (`chat:<ctxid>`) and
  `$store.sidebar.rowMenuKind`, and render only when `rowMenuKind === "chat"`;
- close the menu after running (`$store.sidebar.rowMenuClose()`);
- be `<button class="dropdown-item" role="menuitem">` with `<x-icon>` + a `<span>`.

Use this action list, in this order (separators between groups via
`<hr class="dropdown-divider">` or the menu's existing divider style if present):

1. **Open in new tab** — `window.open(`${location.origin}/?ctxid=${encodeURIComponent(id)}`, "_blank", "noopener")`.
   `chats-store.js:41-52` consumes `?ctxid` and selects the chat.
2. **New window** — same URL with
   `window.open(url, "_blank", "popup,width=1200,height=900")`.
3. **Rename…** — reuse `$store.chatNaming.openFromMenu(menuId, "chat")` (plugin already enabled).
4. **Pin / Unpin** — reuse `$store.pinToTop.toggleFromMenu(menuId, "chat")`; ensure
   `plugins/_pin_to_top/.toggle-0` is removed so the store asset and API are served.
5. **Mark unread / Mark read** — flags API; unread renders a dot in the row (B3).
6. **Copy ID** — `navigator.clipboard.writeText(id)` then
   `toastFrontendSuccess("Chat ID copied", "Chat Actions")`.
7. **Export** — `$store.chats.saveChat(id)` (downloads JSON).
8. **Move to project** — submenu listing projects from
   `$store.projects.projectList` plus "No project"; call
   `callJsonApi("projects", {action: name ? "activate" : "deactivate", context_id: id, name})`,
   then `$store.projectScope.load(true)` and toast. Do not use `projectsStore.activateProject`,
   which acts on the selected chat, not this row.
9. **Archive** — flags API `archived:true`; toast; list refresh.
10. **Delete** — `$store.chats.killChat(id)` behind a confirm (`$confirmClick` if the
    item is a button, else `confirm()` inside the handler) **and** clear flags entry.

Do not add "Appearance" or "Branch" in this pass: A0 has project color, not per-chat
color, and branching requires a `log_no` chosen from the transcript
(`plugins/_chat_branching/api/branch_chat.py:97-127`). Track them in plan 012.

### B3. Unread dot + archive filtering

- In `chat-tree.html` (core) the row has no unread slot. Do not edit core: add a
  webui extension `extensions/webui/chat_row_rendered/` that decorates the row element
  (`context.id`) with a dot when flags say unread (the seam passes `{element, context, id}`;
  see `chat-tree.html:6-17`).
- Selecting a chat clears unread: listen for `chat-selected`/selection change in the
  store, or call flags `set` from `chatsStore.selectChat` via a `send_message_before`-style
  extension. Simpler: in the flags store, an Alpine `x-effect` on
  `$store.chats.selected` clears that id and reloads flags.
- Archived chats stay in `chatsStore.contexts` (server truth) and are filtered only by
  the view (plan 008 filter). The default list is not changed in this plan.

### B4. API/UI tests

- `usr/plugins/a0_chat_actions/tests/test_flags.py`: set/list/clear, unknown context
  rejected, prune-on-read for a missing chat file, atomic write (temp file removed).
- Do not touch the live user chat store in tests: write flags to a `tmp_path` by
  monkeypatching the helper path function.

## Acceptance

1. With scope `Work`, the header `+` creates a chat with `project.name === "Work"`
   (check server `chat_create` response + list row).
2. Scoped list is ordered by last message time; a chat that just received a message
   jumps to the top on refresh.
3. Menu shows all ten actions for a chat, none for a task.
4. Pin moves the row to the top and survives reload; Unpin restores order.
5. Mark unread shows a dot; opening the chat clears it; Mark all read clears all.
6. Copy ID puts the exact context id on the clipboard.
7. Export downloads `<ctxid>.json`; Move to project changes the row's project and the
   scoped list membership; Archive hides the row until the Archived filter is on.
8. Delete removes the row immediately and the chat file is gone from `usr/chats/<id>`.

## Verification (run after execution)

```bash
cd /home/walos/G/work/agent-zero-native
.venv/bin/python -m pytest usr/plugins/a0_chat_actions/tests usr/plugins/a0_nested_projects/tests -q
node --check usr/plugins/a0_chat_actions/webui/*.js
```

Live: restart the service, open `/`, scope into `Work`, then exercise every menu action
with the browser; quote the observed DOM/API results. A pytest pass alone is not proof.

## Risks / constraints

- Do not edit core `webui/**`; all UI work belongs in the plugin or the nested-projects
  plugin.
- Do not reopen `_sidebar_folders`/`a0_superordinates`; they hijack the list view.
- `usr/state/chat_flags.json` is user data: never delete it wholesale, never log ids'
  content.

## Implementation notes (2026-11-06)

- Reused the existing `_chat_naming` Rename and `_pin_to_top` Pin menu items instead of
  duplicating them. `_pin_to_top` is `always_enabled: true`, so its menu item and API
  were already active; deleting the stale `.toggle-0` was cleanup only, not a behavior
  switch. `a0_chat_actions` owns only the new actions.
- Archive is filterable immediately through a small archive toggle in the scoped
  header (`a0ProjectShowArchived`), so the action never makes a chat unreachable before
  plan 008 ships the full view-options menu.
- The scoped New Chat capture handler lives in `projects-scope-store.js`
  (`bindNewChat`), with a boot guard so remounts do not stack timers/listeners. It
  returns without intercepting when `scope === ""` so "All projects" keeps the core
  inherit-project behavior (`project_name` omitted, not `""`).
- Live evidence: `#newChat` created `VOTxDx5r` with `project.name === "Agentic"` then
  the test chat was deleted; at the root, with a `home-walos` chat selected, New Chat
  inherited `home-walos` (not deactivated); unread dot persisted across reload and cleared on row
  click; pin moved a top-level chat to the first row; archive hid the row and the header
  toggle restored it; Copy ID put `4MNwxv7p` on the clipboard; Export captured
  `/tmp/a0-dl/TXY6EGcK.json` (4,610,073 bytes); Move-to-project modal listed 11
  projects + No project. Tests: 17 passed across the three plugin suites; conformance
  passes for both plugins.
- Not proven live: "Open in new tab"/"New window" popup (synthetic clicks do not carry
  a user gesture in headless automation) — the URL path `/?ctxid=` is already exercised
  by `chats-store.js`, but verify with a real click before calling it done.

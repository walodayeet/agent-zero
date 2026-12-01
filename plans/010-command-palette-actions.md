# 010 — Command palette: actions, projects, sessions

**Status:** ready. **Priority:** 4. **Depends on:** 007 (actions/flags), 008 (view options), 009 (optional shortcuts).
**Executor:** no session context; this file is complete.

## Goal

Turn `a0_command_palette` from a launcher with five static actions into the app's
action surface: every chat action, every navigation target, and every view toggle is
reachable by typing, grouped, and runnable against the current chat/scope.

## Current state (verified)

- Palette lives in `usr/plugins/a0_command_palette/webui/command-palette.js`.
- Public contribution API: `registerCommand`, `registerCommands`, `unregisterCommand`
  exported at module scope and attached to `globalThis.a0CommandPalette` from
  `initCommandPalette()` (`command-palette.js:838-865`).
- Built-in commands today: new chat, settings, plugins, toggle sidebar, task dashboard
  (`buildStaticCommands`, around lines 211-292), plus chat title search (up to 12 idle
  chats, `MAX_IDLE_CHAT_RESULTS`).
- Action commands are limited. No project navigation, no view toggles, no per-chat
  actions, no settings-section jump beyond plugins.
- Palette scans `globalThis.a0CommandPaletteCommands` and registered contributions on
  every open; contributions are deduped by id.
- `openSettings(tab, section)` exists (line 190) and supports settings section ids.

## Design — new plugin `usr/plugins/a0_command_actions`

Do not edit `a0_command_palette`; contribute from a separate toggleable plugin.

```yaml
name: a0_command_actions
title: Command Actions
description: Chat, project, and view actions for the command palette.
version: 0.1.0
settings_sections: []
per_project_config: false
per_agent_config: false
capabilities: []
```

`extensions/webui/initFw_end/register.js`:

```js
import { registerCommand } from "/plugins/a0_command_palette/webui/command-palette.js";
```

Register only when the palette module is available; wrap the whole registration in
`try/catch` and log one warning on failure. Keep a `disposers` array so a future
unmount can unregister. Do not import the palette's internals.

### Command set

All commands need `id`, `title`, `group`, `icon`, `keywords`, `run`. Use current state
read lazily inside `run` (never capture a stale id at registration).

**Chats (current context)**

- `chat.copy_id` — Copy chat ID
- `chat.export` — Export current chat (`chats.saveChat(id)`)
- `chat.pin_toggle` — Pin/Unpin current chat (`pinToTop.togglePin("chat", id)`)
- `chat.mark_unread` — Mark current chat unread (007 flags API)
- `chat.archive` — Archive current chat (007 flags API; then `projectScope.load(true)`)
- `chat.delete` — Delete current chat (confirm, then `chats.killChat(id)`)
- `chat.open_new_tab` — Open current chat in a new browser tab
  (`window.open(`${origin}/?ctxid=${id}`, "_blank", "noopener")`)
- `chat.move_project` — Move current chat to project… (dispatch a modal; see below)

**Projects**

- One command per root and child project: `project.open.<name>` → `projectScope.enter(name)`.
- `project.all` — All projects (`projectScope.back()`).
- `project.no_project` — No project (`projectScope.enterNoProject()`).
- `project.manage` — Manage projects (`projectsStore.openProjectsModal()`).
- `project.new_chat` — New chat in current project (`projectScope.newChat()`).

**View**

- `view.options` — Sessions view options → `window.dispatchEvent(new CustomEvent("a0:open-view-options"))` (plan 008 listener).
- `view.mark_all_read` — Mark all visible chats read (007 flags API).
- `view.toggle_archived` — Toggle archived filter (plan 008 view state).
- `view.reset` — Reset view to defaults.
- `view.collapse_all` — Collapse all groups.
- `view.sort_updated` / `view.sort_created` / `view.sort_name` — Set ordering.

**Navigation**

- Settings sections: Models, Skills, Plugins, Interface, Agent, Memory/Knowledge
  (only ids that exist in the settings UI; verify before shipping).
- `nav.shortcuts_help` — Open the shortcut sheet (009), if installed.
- `nav.task_dashboard` — existing built-in already covers this; skip duplicates.
- `nav.right_canvas` — Open the right canvas with the latest surface, if any.

### Move-to-project modal

Add `webui/move-project.html` + store method:

- List `projectsStore.projectList` plus "No project".
- On select: `callJsonApi("projects", {action: name ? "activate" : "deactivate", context_id: id, name})`,
  then `projectScope.load(true)`, toast, close.
- Reuse the same modal from plan 007's row submenu if that ships first; otherwise
  implement here and have 007 call it. Do not build two move flows.

### Search behavior

Keep the palette's existing title search. Do not add full-text message search in this
plan. Ensure contributed chat commands appear in the "Actions" group, not mixed with
chat results; group order already puts Actions first.

## Tests

There is no DOM test harness for the palette; test the pure command descriptors:

- Export a `buildCommands({stores, location})` function from the plugin module and
  unit-test it with fake stores (node:test):
  1. includes current-chat commands only when a chat id exists;
  2. project commands reflect `projectScope.rows` (root + children, one command each);
  3. no duplicate ids across groups;
  4. `run` calls the expected store method with the current id (spies).
- `node --check` every new JS file.

## Acceptance

1. `Ctrl/Cmd+K` → typing "pin" shows Pin chat; running it pins the selected chat and
   the row moves to the top after the list refresh.
2. Typing a project name shows "Open project X"; running it enters that scope and the
   sidebar shows its chats.
3. "Export current chat" downloads the JSON; "Copy chat ID" matches the selected id.
4. "Sessions view options" opens the filter menu (008), and "Mark all read" clears
   unread dots.
5. Commands are absent (not throwing) when no chat is selected or the palette is
   disabled.
6. Palette still opens and searches chats with the plugin disabled.

## Verification

```bash
cd /home/walos/G/work/agent-zero-native
node --test usr/plugins/a0_command_actions/webui/commands.test.mjs
node --check usr/plugins/a0_command_actions/extensions/webui/initFw_end/register.js
```

Live: open the palette, search each group, run the top three actions, quote the
observed DOM/API result. Do not claim palette success from unit tests alone.

## Risks

- Do not edit the palette's internal `contributions` array; use the exported API only.
- The palette reads contributions at open time; registering after first open is fine.
- Command ids are global: prefix with `chat.`, `project.`, `view.`, `nav.` to avoid
  collisions.

## Implementation notes (2026-11-06)

Shipped as `usr/plugins/a0_command_actions` with 26 node tests. It publishes a
deduplicated descriptor list into `globalThis.a0CommandPaletteCommands` immediately,
then registers through the palette API when available. **Do not await that API**:
`callJsExtensions` runs `initFw_end` hooks sequentially and this plugin sorts before
the palette, so awaiting delayed the palette by the full timeout.

The first implementation awaited 5s and lost the registration; the ledger caught it.
Fixed by publishing globally first and detaching the API registration. Project
commands re-sync every 2s and publish through the same global array.

Live evidence: palette opened with 38 contributions; `Sessions view options` ran and
opened the 008 menu; `Open project Work` changed scope Agentic→Work; chat actions
(Copy ID, pin, export, archive, move, delete) resolve the selected id lazily.

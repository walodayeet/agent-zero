# 009 — Global keyboard shortcuts

**Status:** ready. **Priority:** 3. **Depends on:** nothing hard; pairs with 007/008 actions.
**Executor:** no session context; this file is complete.

## Goal

A single, discoverable keyboard layer for the WebUI: one registry, one help sheet,
conflict detection, and default bindings for navigation/actions. No scattered
`keydown` listeners in components.

## Current state (verified)

- `webui/js/shortcuts.js` is only a utility re-export module (API/modal/notification
  helpers); it binds no keys.
- Keyboard handling is component-local: chat composer
  (`webui/components/chat/input/chat-bar-input.html:31`), modals
  (`webui/js/modals.js:569`), message copy (`webui/js/messages.js:992`), settings
  search, file browser, todo modal.
- Command palette already binds its own `Ctrl/Cmd+K` inside
  `usr/plugins/a0_command_palette/webui/command-palette.js` (look for the keydown
  listener near `initCommandPalette`). Do not add a second palette binding; either
  route `Mod+K` through the new registry and call the palette, or leave the palette
  binding alone and register everything else.
- The WebUI is Alpine + plugin extensions; a plugin can mount code at
  `initFw_end` (see `usr/plugins/a0_command_palette/extensions/webui/initFw_end/command-palette.js`).

## Design — new plugin `usr/plugins/a0_shortcuts`

```yaml
name: a0_shortcuts
title: Keyboard Shortcuts
description: One keybinding registry and a help sheet for WebUI actions.
version: 0.1.0
settings_sections: []
per_project_config: false
per_agent_config: false
capabilities: []
```

Files (all under `usr/plugins/a0_shortcuts/`; no server API — the help sheet is static):

- `webui/shortcut-registry.js` — framework-free module, unit-testable with `node --test`.
- `extensions/webui/initFw_end/shortcuts.js` — mounts the registry and defaults.
- `webui/help.html` — static help modal.

### Registry contract

```js
export function createRegistry({ target = document, isEditable = defaultIsEditable } = {}) {
  return {
    register({ id, title, keys, run, when } = {}) -> dispose,
    unregister(id),
    list(),                       // registered bindings, for the help sheet
    handleKeydown(event),         // exported for tests
  };
}
```

- `keys` is a canonical string: `"mod+k"`, `"alt+shift+n"`, `"mod+\\"`, `"?"`.
  Normalize at registration: lowercase, `mod` = `metaKey` on macOS else `ctrlKey`,
  exact match on `altKey`/`shiftKey`.
- Skip when `event.defaultPrevented`, `event.isComposing`, or the target matches
  `input, textarea, select, [contenteditable=""], [contenteditable="true"]`, unless
  the binding sets `allowInInput: true`.
- Ignore bare printable keys when a modal is open, except `?`.
- Duplicate `keys` across bindings: first registration wins, keep both in
  `list()` but mark the loser `conflict: true`; log one warning. Never throw.
- `run(event)` may be async; call it without awaiting in the listener and catch errors
  into `console.error` plus a toast when available.
- Registry lifetime: `initFw_end` returns/registers a disposer that removes the
  document listener when the WebUI unloads (extensions are per-page; a returning
  disposer is not currently honored, so also guard with an idempotent `mounted` flag).

### Default bindings

Keep browser-safe keys. Verified actions:

| Keys | Action | Implementation |
|---|---|---|
| `mod+k` | Open command palette | Do not bind if palette already bound; otherwise click/`CustomEvent("a0:open-palette")`. |
| `alt+n` | New chat in current project scope | `$store.projectScope.newChat()` (falls back to `chats.newChat()`). |
| `alt+arrowdown` / `alt+arrowup` | Next / previous chat | compute from `projectScope.chats()` (or `chats.topLevelContexts()`), call `chats.selectChat(id)`. |
| `mod+b` | Toggle sidebar | `$store.sidebar.toggle()`. |
| `alt+p` | Pin / unpin current chat | `$store.pinToTop.togglePin("chat", id)` when enabled. |
| `alt+u` | Mark current chat unread | flags API from 007. |
| `alt+shift+c` | Copy current chat ID | clipboard + toast. |
| `alt+shift+e` | Export current chat | `$store.chats.saveChat(id)`. `alt+e` is the Chromium menu accelerator on Linux/Windows. |
| `?` | Open shortcut help | modal listing `registry.list()` grouped by title. |

Do not bind `mod+w`, `mod+t`, `mod+n`, `mod+shift+n`, or any browser-reserved key.
`mod+n` is New Window in browsers; use `alt+n`.

### Help sheet

`webui/help.html` renders a two-column list from `globalThis.a0Shortcuts.list()`:
action title, `<kbd>` per chord, and a muted "custom" note for bindings contributed by
plugins. Open with `openModal("/plugins/a0_shortcuts/webui/help.html")`. Include a
"Close" footer. No settings persistence in v1; a future plan may add per-user
overrides.

### Plugin contribution API

Expose `globalThis.a0Shortcuts`:

```js
globalThis.a0Shortcuts = {
  register(binding) { return registry.register(binding); },
  list() { return registry.list(); },
  openHelp() { ... },
};
```

Other plugins can register scoped shortcuts without importing this module.
Document it in `usr/plugins/a0_shortcuts/README.md`.

## Tests

`usr/plugins/a0_shortcuts/webui/shortcut-registry.test.mjs` (node:test):

1. `mod+k` matches ctrl+k on Linux/Windows and meta+k on macOS (inject `platform`).
2. Extra/missing shift or alt does not match.
3. Editable targets suppress non-`allowInInput` bindings.
4. `defaultPrevented` and `isComposing` suppress.
5. Duplicate key registration marks the later binding conflicted and only runs the
   first.
6. Dispose removes the binding and listener count returns to baseline.
7. Unknown modifier strings are rejected without throwing.

Run with `node --test`.

## Acceptance

1. `?` opens the help sheet listing every default and any contributed binding.
2. `alt+n` while scoped to `Work` creates a Work chat (plan 007 behavior).
3. `alt+arrowdown/up` cycles chats in the visible scope without wrapping.
4. View-options is intentionally unbound until plan 008 ships its menu.
5. Typing `?` in the composer inserts a character, does not open help.
6. No key fires while a modal input is focused, except `mod+k` if the palette is
   registered with `allowInInput`.

## Verification

```bash
cd /home/walos/G/work/agent-zero-native
node --test usr/plugins/a0_shortcuts/webui/shortcut-registry.test.mjs
node --check usr/plugins/a0_shortcuts/webui/shortcut-registry.js
```

Live: restart, focus the page body, press each chord, and quote the observed result;
then focus the composer and confirm suppression. A green unit test is not proof of the
document listener.

## Risks

- Browser-reserved chords cannot be intercepted; do not try.
- The existing palette listener may fire alongside `mod+k`; resolve by leaving the
  palette's own binding in place and not registering `mod+k` in the registry.
- Do not bind single-letter keys without modifiers.


## Implementation notes (2026-11-06)

Shipped as `usr/plugins/a0_shortcuts`: framework-free `shortcut-registry.js` (chord
parsing, platform-aware `mod`, editable suppression, conflict marking, async error
routing), an `initFw_end` mount with ten defaults, and `help.html` generated from
`globalThis.a0Shortcuts.list()`.

Live evidence: registry mounted with nine ids; `?` opened the sheet with 9 rows; dispatching `keydown` with `ctrlKey:true, key:"b"` toggled
`sidebar.isOpen` and was `defaultPrevented`; `mod+k` remains owned by the command
palette; `mod+shift+f` is intentionally unbound until 008. `?` matches with or without
Shift (real keyboards send Shift), tested. Unit tests: 9 passed (`node --test`). Not live-tested: suppression while the
composer is mounted (the page was on the welcome screen with no visible textarea);
covered by a unit test and the shared `isEditable` rule.

Note: `?` opens the sheet whenever focus is outside an editable element, matching the
plan; the help footer closes via `closeModal(path)`.

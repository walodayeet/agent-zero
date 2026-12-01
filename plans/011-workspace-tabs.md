# 011 — Workspace tabs and layouts

**Status:** ready, bounded MVP. **Priority:** 5. **Depends on:** 007 (row actions), 008 (view state) for the best experience.
**Executor:** no session context; this file is complete.

## Reality check (read first)

A0's WebUI renders **one** selected chat (`getContext`/`setContext` is global; the
message renderer targets the single `#chat-history`). Hermes Desktop renders multiple
React session panes; A0 cannot do simultaneous transcripts without decoupling the
renderer from the global context.

This plan therefore ships:

- **Phase A (already in 007):** "Open in new tab" and "New window" use the browser's
  real tabs (`/?ctxid=<id>` is honored by `webui/components/sidebar/chats/chats-store.js:41-52`).
  Each browser tab is a full independent app instance with its own layout.
- **Phase B (this plan):** an in-app **workspace tab strip** where a "tab" is a named
  workspace binding `{ctxid, layout}`. Switching tabs selects that chat and restores
  that tab's layout. Only one transcript is visible at a time.
- **Phase C (not this plan):** side-by-side panes. Requires an architecture change
  (per-pane message renderer and per-pane context) and must be planned separately.

Do not describe Phase B as simultaneous tabs.

## Current state (verified)

- Chat selection is global: `chats.selectChat(id)` → `setContext(id)` then
  `setSelected(id)` (`chats-store.js:153-180`); selection survives reload via
  `sessionStorage["lastSelectedChat"]` (`chats-store.js:53-58`).
- `?ctxid=` in the URL selects a chat and is stripped from the address bar
  (`chats-store.js:41-52`).
- Right canvas state persists globally in `localStorage` via `persist()`/`restore()`
  (`webui/components/canvas/right-canvas-store.js:554-620`) with keys
  `STORAGE_KEY` / `SESSION_STORAGE_KEY` and stores `isOpen`, `activeSurfaceId`, width,
  surface modes. Public actions: `open(surfaceId, payload)`, `close()`, `setWidth(px)`,
  `getSurface(id)`, `railSurfaces`/`panelSurfaces`.
- Sidebar state: `isOpen` flag, `toggle()`, `close()`, section collapse state persisted
  under `localStorage["sidebarSections"]` (`webui/components/sidebar/sidebar-store.js:75-85`).
- Project scope persists `localStorage["a0ProjectScope"]` and has `enter(name)`/`back()`
  (`projects-scope-store.js`).

## Design — new plugin `usr/plugins/a0_workspace_tabs`

```yaml
name: a0_workspace_tabs
title: Workspace Tabs
description: Named workspace tabs that restore a chat and its layout.
version: 0.1.0
settings_sections: []
per_project_config: false
per_agent_config: false
capabilities: []
```

### State

`localStorage["a0WorkspaceTabs"]`:

```json
{
  "active": "tab-1",
  "tabs": [
    {
      "id": "tab-1",
      "title": "Work — Agentic",
      "ctxid": "abc123",
      "scope": "Work",
      "layout": {
        "sidebarOpen": true,
        "canvas": { "isOpen": true, "surfaceId": "task_dashboard", "width": 520 }
      }
    }
  ]
}
```

No server API. Validate on load; drop tabs whose `ctxid` is absent from
`chats.contexts` only after a load completes (a lazy chat may not be resident yet —
keep unknown ids and show a disabled title until resolvable, or resolve via
`chatsStore.selectChat` on switch).

### Store `webui/workspace-tabs-store.js`

- `init()` — load state, ensure at least one tab bound to the current chat, render.
- `captureLayout()` — read sidebar `isOpen`, canvas `isOpen`/`activeSurfaceId`/current
  width (`rightCanvas` exposes `widthStyle()`; store the numeric width used by
  `setWidth`) into the active tab before switching.
- `applyLayout(layout)` — set sidebar open/closed (assign `sidebar.isOpen` after
  `updateLayoutMode`-safe checks, or use `toggle()`/`close()`), call
  `rightCanvas.open(surfaceId)` or `close()` after a microtask, then `setWidth(px)`.
  Guard every store method with `typeof`.
- `switchTo(id)` — `captureLayout()` → `chats.selectChat(tab.ctxid)` →
  `projectScope.enter(tab.scope)` → `applyLayout(tab.layout)` → persist active.
- `openTab(ctxid, title)` — capture, push a new tab with the current layout, switch to
  it if the chat resolves; cap at 8 tabs and toast when full.
- `closeTab(id)` — never close the last tab; if closing active, switch to the
  neighboring tab before removing.
- `renameTab(id, title)` — inline prompt or small modal.
- `reorder(from, to)` — drag/drop on the strip; persist.
- `syncTitles()` — derive title from `chats.displayName(context)` + project label when
  the user has not renamed the tab.

### UI mount point

There is **no existing extension point above the transcript**. Verified ids near the
chat are `chat-top-start`/`chat-top-end` (the time/date row in
`webui/components/chat/top-section/chat-top.html:20,31`), `chat-nav-after` (inside the
composer progress bar), and `sidebar-top-wrapper-*` — none sits above
`#chat-history` (`webui/index.html:253`).

Two options, in order:

1. **Preferred, one-line core seam (needs user approval):** add
   `<x-extension id="chat-workspace-tabs"></x-extension>` immediately before
   `<div id="chat-history"></div>` in `webui/index.html:253`, and document the seam in
   `webui/components/AGENTS.md`. This follows the existing seam architecture; the
   plugin still owns all markup/state.
2. **No core edit:** mount a fixed-position strip from `initFw_end` by inserting it
   before `#chat-area-wrapper` and repositioning with CSS. More fragile across layout
   changes; only use if the user refuses option 1.

A compact horizontal strip above the chat (below the header):

- tab buttons with truncated title, active state, close `×` (not on hover-only for
  touch), and a `+` button ("New tab from current chat").
- `role="tablist"`; keyboard: Left/Right moves focus, Enter activates, Delete closes
  (connects to 009 registry as `alt+shift+[` / `alt+shift+]` for previous/next tab).
- drag to reorder with pointer events; no library.
- overflow: `x-overflow` already exists in the WebUI; prefer it over custom scroll.

If no clean top-of-chat slot exists, register a right-canvas surface instead of editing
core `index.html`. Verify the chosen extension point renders above the transcript and
does not displace the chat header.

### Interaction with existing UI

- Switching tabs must not create chats or change project membership; it only selects.
- A tab's `scope` is used to update the project navigator so the sidebar shows the
  tab's project. This mutates `localStorage["a0ProjectScope"]`; acceptable because scope
  is a view preference.
- Do not persist a layout snapshot on every Alpine tick; capture only on switch/close
  and page `visibilitychange`/`pagehide`.
- Browser tabs remain the answer for true parallel work; add a "Duplicate to new
  browser tab" command to the strip context menu.

## Acceptance

1. Opening two chats produces two tabs; switching tabs changes the visible transcript
   and the project scope to the tab's project.
2. Toggling the sidebar and opening the right canvas on tab A, switching to tab B
   (sidebar closed/canvas closed) and back restores A's layout.
3. Closing the active tab selects the neighbor; closing the last tab is refused with a
   toast.
4. Reload restores tabs and the active tab; the active chat matches.
5. `?ctxid=` links still work; a browser tab opened that way seeds one workspace tab.
6. No duplicate chat creation and no lost messages while switching mid-stream (the
   server turn continues; the transcript for the selected chat is what renders).

## Verification

```bash
cd /home/walos/G/work/agent-zero-native
node --test usr/plugins/a0_workspace_tabs/webui/workspace-tabs.test.mjs
node --check usr/plugins/a0_workspace_tabs/webui/workspace-tabs-store.js
```

Live: create 3 tabs across 2 projects, set distinct layouts, reload, switch through all
three; screenshot each. Quote observed transcript id and layout values. Unit tests for
state normalization/close-last/cap are not UI proof.

## Non-goals

- Simultaneous transcripts / split panes (Phase C; needs renderer refactor).
- Per-tab websocket or server session.
- Saving layouts server-side (per-browser only in v1).
- Electron-style native windows (browser windows already provide this).

## Implementation notes (2026-11-06)

Shipped as `usr/plugins/a0_workspace_tabs` (13 node tests), mounted by inserting a
strip before `#chat-area-wrapper`; no core edit. Layout snapshot includes sidebar and
right-canvas surface/width; `?ctxid=` seeds the first tab.

Review caught that `+`/`addTab` deduped by ctxid and selection rebound the active tab,
so more than one tab was impossible. `openTab` now creates an **empty** tab when the
current chat already owns one; the next chat selection binds that empty tab. This keeps
dedupe for persistence normalization while allowing accumulation.

Live evidence: `+` produced `tab-1` (Fixing my life) + `tab-3` (empty); selecting
`4MNwxv7p` bound `tab-3`; clicking `tab-1` switched back; closing `tab-3` moved to
`tab-1` and refused to close the last tab; canvas `files` open on tab-1, closed on
tab-3, restored to `files` on tab-1; two tabs and active selection survived reload.
Layout restore and canvas-memory both run on chat switch and agreed in the tested flow.


## Layout note (2026-11-06)

The strip owns the top 35px. When visible, `#right-panel.a0-tabs-visible` moves
`#time-date-container` to `top: 20px` (screen y≈40) and adds 42px padding to
`#chat-area-wrapper`, so the time/connection/project cluster sits in the gap and the
transcript starts below it (history y≈77). A MutationObserver tracks Alpine's
`x-show` style so the welcome screen has no reserved gap. Live geometry:
strip y0/h35, status y40/h36, history y77.

## Interaction fixes (2026-11-06)

- On load, unbound empty scratch tabs are dropped unless the empty tab is active;
  this removes the stale "Chat" placeholder that used to sit between real tabs.
- The 6px sidebar resize handle is independent (`a0_sidebar_resize`); its width var
  also drives `#left-panel.hidden` so a resized sidebar fully leaves the viewport.

### Final sidebar shell (2026-11-06)

Default width is 300px; the resize handle positions at `width - 3` (300 → 297) and the
hidden margin uses `calc(-1 * var(--sidebar-width))`, so a 380px sidebar collapses to
`right=0`. Empty tabs are normalized away unless active.

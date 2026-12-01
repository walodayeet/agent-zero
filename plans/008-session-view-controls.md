# 008 — Sessions view: grouping, ordering, show, filters

**Status:** ready. **Priority:** 2. **Depends on:** 007 (scope fixes, flags API, pin store).
**Executor:** no session context; this file is complete.

## Goal

Add a Hermes-style view-options menu to the project-scoped chat list: grouping,
ordering, row metadata, filters, archived visibility, collapse/expand, reset, and
mark-all-read. Preferences are per browser, persisted in `localStorage`, and must not
touch server chat data.

Hermes reference semantics (`~/.hermes/hermes-agent/apps/desktop/src/app/chat/sidebar/filter-menu.tsx`):

| Control | Hermes options | A0 mapping |
|---|---|---|
| Grouping | date, profile, project, status | date, profile, project, status |
| Ordering | updated, created, status, tokens, cost, manual | updated, created, name, status |
| Show | updated, preview, tokens, cost, pr, profile | updated, created, project, profile |
| Filters → Status | needs-input, working, unread, draft, idle | working, unread, idle |
| Filters → Project | checkbox list | checkbox list |
| Filters → Profile | checkbox list | checkbox list (from `agent_profile`) |
| Other | archived, reset defaults, collapse all, mark all read, inbox style | archived, reset defaults, collapse all, mark all read |

## Current state (verified)

- List view: `usr/plugins/a0_nested_projects/extensions/webui/sidebar-chats-list-view/projects-scope.html`.
  It renders a header, project rows, and core `chat-tree.html` rows from
  `projectScope.chats()` (`usr/plugins/a0_nested_projects/webui/projects-scope-store.js:46-52`).
- Core header seam: `webui/components/sidebar/chats/chats-list.html:20`
  `<x-extension id="chats-header-controls">`; existing provider
  `plugins/_sidebar_folders/extensions/webui/chats-header-controls/options.html`
  is currently disabled and must NOT be re-enabled (it registers a competing view).
- Context rows carry `id`, `name`, `created_at` (ISO string), `last_message` (ISO
  string), `running`, `paused`, `project {name,title,color}`, `agent_profile`,
  `agent_profile_label`, `log_length` (`agent.py:282-304`,
  `helpers/state_snapshot.py:126-151`). There is no preview text, token count, or cost
  per chat; do not invent them.
- Pin sorting lives in `plugins/_pin_to_top/webui/pin-to-top-store.js` (`sortItems`,
  `isPinned`) and is disabled by `.toggle-0`; 007 re-enables it.
- Archive/unread flags come from 007's `a0_chat_actions` flags API and store.

## Design

Add one module inside the nested-projects plugin rather than a second plugin:

- `usr/plugins/a0_nested_projects/webui/project-view.js` — pure view-model functions
  (`normalizeView`, `matchesFilters`, `sortRows`, `groupRows`, `dateBucket`) exported
  for testability.
- `usr/plugins/a0_nested_projects/extensions/webui/chats-header-controls/view-options.html`
  — the filter button and dropdown, teleported/hosted by the core header seam.
- Extend `projects-scope-store.js` with `view` state, `visibleChats()`,
  `groupedChats()`, `allChatsMatched()`, `setView()`, `resetView()`, `toggleGroup()`.

### View state (localStorage key `a0ProjectView`)

```js
{
  grouping: "none" | "date" | "project" | "status",
  ordering: "updated" | "created" | "name" | "status",
  show: { updated: true, created: false, project: false, profile: false },
  filters: { status: [], projects: [], profiles: [], archived: false },
  collapsed: [] // group ids
}
```

Validate unknown values on load and fall back to defaults. One writer: `setView(patch)`
merges and persists; all controls call it.

### Row pipeline (order matters)

1. **Scope** — `projectScope.chats()` already restricts to the active scope and
   excludes subagent children (`parent_context_id`).
2. **Archive** — hide `flags[id].archived` unless `filters.archived`.
3. **Filters** — status (`running`; `unread` from flags; `idle` = not running),
   project names, profile names. Empty arrays mean "no filter".
4. **Pin** — stable partition pinned-first, then pin timestamp (call
   `pinToTop.sortItems("chat", rows)` only after step 3; do not re-sort inside).
5. **Sort** — updated (`Date.parse(last_message)`), created (`Date.parse(created_at)`),
   name (`displayName` localeCompare), status (running first, then updated).
6. **Group** — `none` (flat), `date` buckets: Today, Yesterday, Previous 7 days,
   Previous 30 days, Older (local time); `project` (only meaningful in All projects);
   `status` (Running, Unread, Idle).

`groupedChats()` returns `[{ id, label, rows }]`. Groups are ordered as above;
collapsed state suppresses rows but keeps the header with a count.

### UI

Header button (icon `list_filter`, title "View options", `aria-haspopup="menu"`) in
`chats-header-controls`; dropdown groups:

- **Grouping** — radio items (None, Date, Project, Profile, Status).
- **Ordering** — radio (Updated, Created, Name, Status).
- **Show** — checkboxes (Updated, Created, Project, Profile).
- **Filters → Status** — checkboxes (Working, Unread, Idle).
- **Filters → Project** — checkbox list from `projectScope.rows` roots/children;
  disabled when scoped (scope already narrows) but still shown in All projects.
- **Filters → Profile** — checkbox list of distinct `agent_profile_label` values in
  the current scope.
- **Archived** — checkbox "Show archived".
- Separator.
- **Reset to defaults** — `resetView()`.
- **Collapse all** — set every current group id in `collapsed`; if all collapsed,
  "Expand all" instead.
- **Mark all as read** — call 007 flags `mark_all_read` with the currently visible ids,
  then refresh flags.

Keep the menu open while toggling options (do not close on click); only the three
actions at the bottom dismiss. Use `event.stopPropagation()` inside the dropdown.

Each row: extend the existing `<li class="chat-tree-item">` wrapper with
`.a0-scope-chat-row` and, when `show.updated`/`show.created`, render a muted second
line under the core component (do not edit `chat-tree.html`): timestamp, project
label, profile label as small spans. Use `title` attributes for full values.

Empty state: "No chats match these filters." with a "Reset filters" button when any
filter is active; otherwise keep "No chats in this project."

## Acceptance

1. Opening the menu and changing Grouping to Date renders date headers with counts.
2. Ordering Updated puts the most recently active chat first (takes effect after the
   comparator fix in 007).
3. Status filter "Working" shows only `running` chats; "Unread" only flagged chats.
4. Archived off hides archived chats; on shows them; the choice survives reload.
5. Show → Updated renders a timestamp line; Show → Profile renders the profile label.
6. Collapse all collapses every group; expand restores; state survives reload.
7. Mark all as read clears every visible unread dot.
8. Reset restores defaults and the flat list.
9. No console errors; default list (`_sidebar_folders` disabled) is unaffected.

## Verification

```bash
cd /home/walos/G/work/agent-zero-native
node --test usr/plugins/a0_nested_projects/webui/project-view.test.mjs   # new pure tests
node --check usr/plugins/a0_nested_projects/webui/projects-scope-store.js
.venv/bin/python -m pytest usr/plugins/a0_nested_projects/tests -q
```

Pure tests must cover: date bucketing around midnight, stable pin partition, status
filter, archived toggle, unknown persisted values, and empty filters. Live-verify each
menu control in the browser and quote the observed row order/count.

## Non-goals

- Message full-text search (the disabled `_sidebar_folders` search API is not loaded;
  ask before adding a backend search endpoint).
- Token/cost metadata (not in `AgentContext.output()`).
- Inbox/card row style (needs preview text; defer to plan 012).
- Manual drag ordering (requires a persisted order store; defer).

## Implementation notes (2026-11-06 — superseded by the Hermes-flow rewrite below)

First pass shipped in `a0_nested_projects`: `webui/project-view.js` (normalize/filter/sort/group) plus `webui/session-dates.js`
(5 date-bucket tests) and `project-view.test.mjs` (22 tests), store view state (`a0ProjectView`), header `chats-header-controls`
menu, grouped shadow-DOM-free rendering with optional metadata line, archive/profile
filters, collapse/expand, mark-all-read via flags, reset.

Deviations: filter icon `filter_list` (not a Material ligature `list_filter`);
`collapseAll()` is a no-op and the menu item is disabled when grouping is `none` — the
flat list has one unlabelled group, and collapsing it hid every row with no header to
reopen it.

Live evidence: menu opened with all sections; Date grouping headers
`Previous 7 days / Previous 30 days / Older` counted 2+10+4=16; ordering Name put
`Add ElevenLabs…` first inside each group; Show→Project doubled metadata items 16→32;
collapse-all kept 0 rows only when a grouping existed and state survived reload;
unread filter narrowed 16→1; archived hide/show toggled correctly; Mark all read
emptied flags; Reset restored `grouping=none, ordering=updated`. Two independent
verification agents returned PASS 6/6 and PASS 7/7 (including palette execution).

## Hermes-flow rewrite (2026-11-06, user feedback)

The first 008 pass kept a project-overview-only scope: entering a project showed
child project *rows* and required another click, there was no flat all-sessions view,
no pinned section, and date grouping used "Previous 7 days" buckets instead of Hermes
separators. Rewritten:

- **View switch** at the top: `Sessions` (all top-level chats, no project rows) and
  `Projects` (project groups). Persisted through `view.grouping` (`date` ↔ `project`);
  the filter menu's Grouping → Updated/Project also switches it.
- **Pinned section above both views**, driven by `_pin_to_top`, removed from the lists
  below (no duplicate rows). Pin changes refresh it.
- **Projects view shows every chat without drilling**: All projects renders each root
  project, its own chats, then its child-project headers and their chats. Entering a
  parent keeps parent + child chats visible; `← All projects` returns.
- **Date separators** (`webui/session-dates.js`, port of Hermes
  `lib/time.ts` + `lib/session-date-groups.ts`): unlabelled recent head (≈5 chats, cut
  at a ≥30 min pause), then Earlier today / Yesterday / Earlier this week / Last week /
  Earlier this month / month / month+year, with 4 AM day rollover and locale week
  start. Dividers are collapsible; ordering other than Updated renders a flat list.
- **Flat render rows**: the view renders one `x-for` over `sidebarRows()`
  (`section | project | divider | chat`) because nested `<template x-for>` inside
  `<template x-if>` did not initialize reliably in this Alpine build.
- **Profiles group/filter by `agent_profile` key**, display `agent_profile_label`;
  the earlier label-first comparison split one profile into "Agent 0" + "agent0".
- **New Chat**: root/sessions passes `undefined` (core inherits the selected chat's
  project); `__no_project__` is the only explicit `""`; project headers pass their name.
- **Root view-options**: available in Sessions; project mode also works at All projects.
  Flat-list collapse trap removed (date/project rows provide headers).
- **Plugin assets are network-first** now: `webui/sw.js` excludes `/plugins/` and
  `/usr/plugins/` so sidebar/plugin updates are not stuck in the cache-first worker.

Live: Sessions/Projects switch, pinned above, date labels (Yesterday, Earlier this
week, Last week, October, September, August), Work→Agentic/G-work/speedbench chats all
visible without drilling, All projects chat count 164 (163 unpinned), collapse divider
164→149, Alt+N at All sessions created an Agentic chat (then deleted).


## Project hierarchy config (2026-11-06)

`Agentic` was moved from under `Work` to a root parent; `home-walos` was un-nested from
`Personal` (its stale state entry was cleared). Current roots: `Agentic`, `home-walos`,
`Personal` (+ Life/Linux/walos-tmp), `Work` (+ G-work/hermes/hermes-agent-latency-work/
speedbench). Explicit projects with zero chats stay visible so a first chat can be
created from their header.

### Dense rows + spacing (2026-11-06)

Hermes' dense sidebar rows are name-only; the date separators carry recency. `show.updated`
now defaults to false and a one-time `a0ViewDenseRowsV1` migration clears the stale
per-row timestamp. Chat rows use `4px 3px 5px`, project headers `7px`, date dividers
`11px 6px 6px`, and flow rows are separated by 2px. The optional Show → Updated
checkbox still restores the metadata line. Live: `show.updated=false`, no date under
chat names, header 39px, row ~43px (with padding), sidebar 300px.


### Hermes project placement reconciliation (2026-11-06)

Compared every A0 chat carrying `output_data.hermes_session_id` with Hermes
`sessions.cwd`/`git_repo_root` and `projects.db` folder ownership. **89 chats were in
the wrong A0 project**:

| A0 before | Hermes target | Chats |
|---|---|---|
| G-work | Terahonyx | 36 |
| Life | Personal | 24 |
| Linux | Personal | 3 |
| home-walos | no project | 18 |
| speedbench | no project | 5 |
| hermes-agent-latency-work | no project | 1 |
| walos-tmp | no project | 1 |
| Personal | no project | 1 |

Created the A0 **Terahonyx** project and moved all 89 through
`projects.activate_project`/`deactivate_project` (lazy chats hydrated by
`AgentContext.use`; each save updates the chat index). Backup of old/new ids:
`/tmp/a0-project-reassign-20261106-135919.json`. Final on-disk distribution:
`Agentic 49`, `Terahonyx 36`, `Personal 30`, `none 142` (122 Hermes-no-project + 20
A0-only chats) — exactly the Hermes target counts. Empty import shells remain
configured but are hidden from the overview.

### Child sessions counted and visible (2026-11-06 follow-up)

Project headers now count **every context in the project**, including subagent/child
contexts, while rendering top-level rows; the core `chat-tree` nests the 93 children.
`ensureParentsExpanded()` marks every parent expanded once per page (13 parents), so
the imported child sessions are visible under their parents instead of looking missing.
Counts now match Hermes: Agentic **49**, Personal **30**, Terahonyx **36** (A0 had 257 chats: 237 Hermes-linked + 20 local. The two unmatched Hermes rows were
**visible** `source=oneshot` jobs (hidden=0, archived=0), not hidden; they were imported
as A0 chats `3cs3Li1G` / `KIuIR6Rf`, recorded in
`usr/state/hermes_oneshot_import_20261106.json`. Final: **239/239 Hermes sessions linked**,
259 A0 chats total (20 A0-only), project totals Agentic 49 / Personal 30 / Terahonyx 36 /
No project 144, 166 top-level rows + 93 nested child rows all visible. Rollback map copied to
`usr/state/project_reassign_backup-20261106-135919.json` (0600).

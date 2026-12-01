# Plugins And Development Workflow

## Source Anchors

- Plugin contract: `/a0/plugins/AGENTS.md`
- Plugin helper code: `/a0/helpers/plugins.py`
- Plugin entrypoints: `/a0/skills/a0-create-plugin/SKILL.md` and `/a0/skills/a0-manage-plugin/SKILL.md`
- Root development contract: `/a0/AGENTS.md`

## Capabilities And Scaffolding

Plugins declare side effects in `plugin.yaml` `capabilities:` (`fs.write.any`,
`llm.call`, `secrets.read`, `subprocess`, …). `A0_PLUGIN_GATE` defaults to
`shadow`: decisions are audited in `usr/state/plugin_audit.jsonl`, nothing is
blocked. Grants live in `usr/state/plugin_grants.json` and are managed through
`/api/plugin_capabilities`. Bundled plugins are trusted; user plugins are gated.

Create plugin trees with `python scripts/new_plugin.py` (or POST the spec to
`/api/plugin_scaffold`): manifest, lifecycle hooks, tool + prompt, extension,
WebUI and API stubs, and a test.

## Plugin-First Rule

Plugins are the primary way to extend Agent Zero. A plugin can bundle:

- `plugin.yaml`
- `default_config.yaml`
- `hooks.py` (required for setup, dependencies, initialization, and cleanup)
- `execute.py` (optional non-lifecycle manual action only)
- `tools/`
- `api/`
- `helpers/`
- `prompts/`
- `skills/`
- `extensions/python/`
- `extensions/webui/`
- `webui/`
- plugin-local docs and assets

Use root framework directories only when changing bundled framework behavior itself. For custom or experimental work, use `usr/plugins/<plugin>/` unless the task is explicitly to change a bundled plugin.

## Imports And Runtime

- Bundled plugins under `plugins/` may use `plugins.<plugin_name>...` imports.
- User plugins under `usr/plugins/` should use `usr.plugins.<plugin_name>...` imports.
- Avoid `sys.path` hacks and symlink-dependent imports.
- `hooks.py` runs inside the framework runtime (`/opt/venv-a0` in Docker). Install/update setup and dependency installation belong in `install()`; cleanup and removal of owned dependencies belong in `uninstall()`. Never use `execute.py` for these operations. Follow the required lifecycle contract in `a0-create-plugin`.
- If a plugin must prepare the agent execution runtime or system packages, it must explicitly target that environment in a subprocess.

## Manifest And Configuration

Every plugin needs `plugin.yaml`. Runtime fields include:

- `name`
- `title`
- `description`
- `version`
- `settings_sections`
- `per_project_config`
- `per_agent_config`
- `always_enabled`

Defaults belong in `default_config.yaml`. Runtime user settings belong under `usr/`.

Settings resolution order is project/profile, project, user/profile, user plugin config, then bundled `default_config.yaml`.

## Activation And Cleanup

- Global and scoped activation are independent.
- Activation files use `.toggle-1` for ON and `.toggle-0` for OFF.
- `always_enabled: true` forces ON and disables UI toggles.
- Plugin deletion or disablement should not leave unmanaged services, symlinks, or files outside plugin-owned paths unless explicitly documented with cleanup.

## Routes And UI

Plugin routes:

| Route | Purpose |
|---|---|
| `GET /plugins/<name>/<path>` | Static/plugin web assets. |
| `POST /api/plugins/<name>/<handler>` | Plugin API handler. |
| `POST /api/plugins` | Plugin management actions. |

Plugin settings UIs should bind saved values to `config.*` and modal-only state/actions to `context.*` through `$store.pluginSettingsPrototype`.

Plugin UI errors, warnings, success, and info should use the A0 notification system.

## Workflow

1. For authoring, changes, review or contribution, load `a0-create-plugin` and its relevant references.
2. For finding useful plugins or managing installed ones, load `a0-manage-plugin`.
3. Honor a stated local/community target; ask only if that choice is missing before creating a new plugin.
4. Read `plugins/AGENTS.md` and any plugin-local `AGENTS.md`.
5. Keep changes inside the plugin boundary unless shared framework behavior truly belongs in root code.
6. Update plugin docs/DOX when behavior, configuration, routes, hooks or cleanup changes.

## Plugin Toolchain (current)

- `python scripts/new_plugin.py …` scaffolds a valid plugin (manifest,
  capabilities, lifecycle, tool + prompt, extension/WebUI/API stubs, test).
- `python scripts/plugin_conformance.py <plugin>` checks manifest, capabilities,
  lifecycle, tools/prompts, hook points, WebUI seams, hygiene.
- `A0_PLUGIN_DEV=1` reloads plugin modules and WebUI caches on file changes.
- `python scripts/plugin_admin.py <status|capabilities|diff|infer|telemetry|migrate|sign|verify|set_export|reload|conformance>`
  is the single admin surface (also `/api/plugin_admin`).
- `settings_schema:` derives the config UI; `runtime: subprocess` isolates hooks;
  `helpers.plugin_events` is the inter-plugin bus; `migrations/` runs on install.

## Hook Performance Rules

Extensions run on the agent's hot path. A plugin that blocks or scans against
the whole state degrades every turn:

- **Prompt hooks** (`message_loop_prompts_before|after`, `monologue_start`,
  `before_main_llm_call`): never do slow I/O inline. Either cache per turn /
  per user message (see `a0_mnemosyne.helpers.recall` cache keyed by message) or
  move the work to a background task and inject on the next iteration
  (`auto_recall_delayed: true`, bounded `auto_recall_max_wait_s`).
- **Per-iteration reads** must be memoized. Example: the workdir tree hook caches
  its render for 30 s (`_TREE_CACHE`) instead of walking the tree per model call.
- **Background loops** (maintenance, warm-up, retention) start from a
  `startup_migration` extension in a daemon thread with an initial delay; they
  must never block HTTP start or a turn and must swallow their own exceptions.
- **Fire-and-forget work** at `monologue_end` uses `asyncio.create_task` with a
  done-callback so a failure cannot surface in the answer.
- If a plugin adds config keys, make sure the plugin's config hook/normalizer
  returns them (`_browser` once dropped `xvfb_display` because
  `normalize_browser_config` had no entry). Otherwise runtime reads `None`.

## Bounded Data (retention)

Plugins that write files/rows must bound them:

- Append-only files: trim to a line/size cap on write or register the path in the
  `a0_housekeeping` sweep (`metrics`, per-chat `turn-journal.jsonl`,
  `usr/tool-results`, `tmp/browser/sessions`).
- SQLite: grow with usage by design; expose a prune/vacuum knob instead of
  silently keeping everything (see `a0_housekeeping` database stats and
  `vacuum_free_ratio`).
- Never write user data outside plugin-owned paths without documenting cleanup.

## Test Isolation

Module-level fixtures in `tests/conftest.py` already redirect shared state, and
plugin tests must not widen them:

- `isolated_chat_storage` (autouse) → chat files/index in a temp root; a test that
  sets `persist_chat.CHATS_FOLDER` gets its index beside that folder.
- `_isolated_turn_journal` (autouse) → `usr/chats/<id>/turn-journal.jsonl`.
- `A0_LCM_DISABLE_WRITES=1` during tests; use a tmp `A0_TURN_METRICS_FILE`.
- Fixture chats created without these show up in the real sidebar — that is a
  test bug, not acceptable cleanup debt.

## Verification

- Run plugin-specific tests after changing a bundled plugin.
- Run framework tests for touched tools, API handlers, extension points, settings, or WebUI surfaces.
- Smoke-test external-service, browser, desktop, or connector integrations when practical.
- For discovery banners/cards, verify rendering, dismiss behavior, ordering, and CTA behavior.

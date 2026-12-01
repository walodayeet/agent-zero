# Plugin System Capabilities

The plugin platform beyond hooks and manifests: dev loop, conformance, settings
schemas, telemetry, trust/distribution, isolation and data migrations. Everything
here is opt-in at runtime; no existing plugin changes behaviour on upgrade.

Related pages: [Plugin Capabilities (authority gate)](plugin-capabilities.md) ·
[Create A Plugin](create-plugin.md) · [WebUI plugin seams](webui-plugin-seams.md).

## One admin surface

HTTP `POST /api/plugin_admin` and CLI `python scripts/plugin_admin.py <action>`:

| action | purpose |
|---|---|
| `status` | gate mode, dev watcher state, plugin count |
| `capabilities` / `diff` / `infer` | declared vs granted, pending grants, static suggestion |
| `grant` / `revoke` | write `usr/state/plugin_grants.json` |
| `reload` | refresh one plugin's modules and caches |
| `conformance` | run the conformance report |
| `telemetry` | per-plugin latency/error summary |
| `sign` / `verify` / `trust_add` / `trust_remove` | artifact signing and trust store |
| `set_export` / `set_diff` / `set_verify` | reproducible plugin lockfile |
| `migrate` | run pending plugin data migrations (`dry_run`) |
| `settings_generate` | render `webui/config.html` from `settings_schema` |

## Dev loop

**Hot reload** — `A0_PLUGIN_DEV=1` starts a daemon watcher
(`helpers/plugin_dev.py`, `A0_PLUGIN_DEV_INTERVAL`, default 2 s) over
`usr/plugins/*/{extensions,tools,prompts,api,webui}`, `plugin.yaml`, `hooks.py`,
`default_config.yaml`. A change calls `plugins.refresh_plugin_modules()` +
`plugins.clear_plugin_cache()` (which also tells the WebUI to clear caches) and
appends to `usr/state/plugin_dev_reloads.jsonl`. Manual: `GET/POST /api/plugin_reload`.

**Conformance** — `helpers/plugin_conformance.py`, CLI
`python scripts/plugin_conformance.py <plugin> [--json]`, action `conformance`.
Checks manifest, capabilities, lifecycle, tools (compile + prompt presence, with
shared/aliased prompts allowed as warnings), hook points against the real
extension tree **including `usr/plugins` dispatch sites and deferred
`start_task(call_extensions_async, …)`**, WebUI seams against directories, docs and
every `<x-extension id>` slot in `webui/`, hygiene (secrets/artifacts; `__pycache__` and runtime data
dirs only warn), optional `A0_CONFORMANCE_BUDGET_MS` instantiation budget.

**Test harness** — `helpers/plugin_testing.py` exposes `fake_agent()`,
`fake_loop_data()`, and `run_hook(plugin, point, **kwargs)` so a plugin's own
pytest suite can execute its hooks and assert results without a server.

## Declarative settings

A manifest may declare `settings_schema:` — a list of
`{id, title, type, default?, description?, options?, min?, max?, required?}` with
`type ∈ text|textarea|number|boolean|select|secret`.

- `helpers/plugin_settings_schema.py`: `validate`, `coerce` (defaults, types,
  clamps, required, secret masking), `render_config_html`, `write_config_html`.
- `save_plugin_config` coerces/validates before hooks run; invalid values raise
  `ValueError`.
- Install/update generates `webui/config.html` when the schema exists and no
  hand-written config page is present.

## Telemetry

`helpers/plugin_telemetry.py` records every user-plugin extension execution
(name, point, duration, error) to `usr/metrics/plugins.jsonl` (8 MB rotation),
unless `A0_PLUGIN_TELEMETRY=0`. Records are buffered in memory (64 rows or 5 s,
daemon flush thread, `flush()` on `summary`/exit), so the hot path does no
`stat`/`open` per hook. `summary(hours)` returns calls/errors/total/p50/p90/p95/max
and top extension points per plugin; `report_text()` prints a compact table.
Wired in `helpers/extension.py` (per-handler `finally`, plus subprocess calls).

## Trust and distribution

- **Signing** — `helpers/plugin_signature.py`: deterministic SHA-256 integrity over
  a plugin tree (excludes caches/signatures), Ed25519 `plugin.sig`, trust store
  `usr/state/plugin_keys.json`, multiple keys for rotation.
  `verify_plugin` / `verify_with_trusted`.
- **Lockfile** — `helpers/plugin_set.py`: `usr/state/plugins.lock.json` with
  version, capabilities, runtime, surfaces, integrity and toggle state per plugin;
  `diff_set` reports added/removed/changed; `verify_set` checks signatures.
- **Capability diff** — `plugin_capabilities.capability_diff(plugin)` shows
  declared vs granted, i.e. what an update would newly request.
- **Scoped secrets** — manifest `secrets:` (`- alias: openai` + `key: OPENAI_API_KEY`,
  or `- slack=SLACK_TOKEN`) declares exactly which store entries a plugin may read.
  `helpers.plugin_secrets.resolve(plugin, alias)` refuses undeclared aliases and
  requires `secrets.read`; `masked()` lists declared aliases with set/unset only.
  This is a declaration fence, not a sandbox (direct manager calls are still audited).
- **Install policy** — `A0_PLUGIN_REQUIRE_SIGNATURE=1` makes the installer refuse
  plugins whose tree does not verify against `usr/state/plugin_keys.json`.
- **Static inference** — `plugin_capabilities.infer_capabilities(plugin_dir)`
  suggests ids from imports/helper usage (evidence, not authority). Used to seed
  manifests when migrating legacy plugins.

## Isolation

Manifest `runtime: subprocess` runs the plugin's extension hooks in a child process
(`helpers/plugin_worker.py`) spoken to over newline-JSON by
`helpers/plugin_subprocess.py`: lazy start, per-call timeout
(`A0_PLUGIN_SUBPROCESS_TIMEOUT`, default 30 s), one restart on crash, `stop_all()`.
`helpers/extension.py` filters those plugin folders before module import (so their
top-level code never runs in the host process) and dispatches one worker call per
plugin/point. Only JSON-safe kwargs cross the boundary (others become
`"<unserializable>"`), and the host checks `subprocess` capability before dispatch.
Limitation: in-process plugins remain in-process Python; only this runtime gives
real containment.

## Events and migrations

- **Event bus** — `helpers/plugin_events.py`: `subscribe(event, callback, plugin=…,
  priority=…)`, `publish(...)` with priority order, captured exceptions, re-entrancy
  queue with depth cap, and `events.publish` capability for plugin publishers.
- **Migrations** — `helpers/plugin_migrations.py`: `migrations/*.py` exposing
  `MIGRATION_ID` + `apply()`; state in `usr/state/plugin_migrations.json`; `pending`,
  `run(dry_run=…)`, `reset`. `helpers/plugins.post_install()` runs pending
  migrations (and schema rendering) after install/update hooks, fail-open.

## Manifest fields added

```yaml
runtime: subprocess          # default: in-process
surfaces: [webui, desktop, connector, cli, channels]
settings_schema: [...]
capabilities: [...]          # see plugin-capabilities.md
secrets:                     # scoped alias -> store key (helpers.plugin_secrets)
  - alias: openai
    key: OPENAI_API_KEY
```

`helpers/plugins.py` exposes `capabilities`, `runtime`, `surfaces`,
`settings_schema` on manifest/list models for UI and tooling.

## Enablement order

1. `A0_PLUGIN_DEV=1`, `A0_PLUGIN_GATE=shadow`, telemetry on (default) → observe.
2. Run conformance over installed plugins; fix real fails only.
3. Add `capabilities:` (use `infer` + audit log), grant, then `enforce`.
4. Export `plugins.lock.json`; sign plugin trees you distribute.
5. Move third-party code to `runtime: subprocess` before trusting it with host files.

## Verification map

| area | tests |
|---|---|
| gate + inference/diff | `tests/test_plugin_capabilities.py` |
| dev reload + API | `tests/test_plugin_dev.py` |
| conformance + harness | `tests/test_plugin_conformance.py` |
| settings schema | `tests/test_plugin_settings_schema.py` |
| telemetry | `tests/test_plugin_telemetry.py` |
| signing + lockfile | `tests/test_plugin_signature.py`, `tests/test_plugin_set.py` |
| events + migrations | `tests/test_plugin_events.py`, `tests/test_plugin_migrations.py` |
| subprocess runtime | `tests/test_plugin_subprocess.py` |
| scoped secrets | `tests/test_plugin_secrets.py` |
| dispatch wiring | `tests/test_plugin_extension_runtime.py` |

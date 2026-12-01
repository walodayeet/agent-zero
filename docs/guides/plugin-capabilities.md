# Plugin Capabilities (authority gate)

Agent Zero plugins run in-process with the framework's own privileges. This page
describes the **plugin authority gate**: manifest-declared capabilities, consent
grants, and an audit trail. It is **consent plus audit, not containment** — a
plugin can still `import os` or `requests` directly, exactly like Hermes plugins.
The gate exists so accidents (a plugin spending your API key, rewriting files
outside its data, silently overriding a bundled tool) are visible, refusable, and
traceable.

## Modes

`A0_PLUGIN_GATE` environment variable:

| mode | behaviour |
|---|---|
| `shadow` (default) | decide, audit, never block. Use this to learn what installed plugins actually do before enforcing. |
| `enforce` | deny with `PluginCapabilityDenied` (repairable error). |
| `off` | no decisions, no audit. |

Bundled plugins (`plugins/<name>/`) are trusted. User plugins
(`usr/plugins/<name>/`) are gated. Attribution walks the call stack for a file
under `usr/plugins/<name>/`, so it covers plugins calling helpers directly.

## Capability ids

| id | gates |
|---|---|
| `tools.override` | replacing/shadowing a bundled tool (audited at plugin discovery; never blocks loading) |
| `llm.call` | LLM calls through `helpers.litellm_transport` |
| `llm.provider_override` | provider/api_base other than the active preset |
| `llm.model_override` | model other than the active preset |
| `secrets.read` | reading the secrets store |
| `secrets.write` | writing the secrets store |
| `fs.write.workdir` | writes inside the install tree / agent workdir |
| `fs.write.any` | writes anywhere else on the host |
| `subprocess` | plugin install/uninstall and lifecycle hooks |
| `webui.inject` | WebUI extension injection |
| `history.mutate` | rewriting history / prompt sections |

## Declaring capabilities

`plugin.yaml` gains an optional list:

```yaml
name: my_plugin
title: My Plugin
capabilities:
  - fs.write.workdir
  - llm.call
```

Rules:

- A manifest **without** a `capabilities` key is *legacy* and stays allowed — the
  gate never breaks pre-existing plugins.
- A manifest **with** the key must declare everything the plugin uses and must be
  granted. Declared-but-not-granted is a denial in `enforce` mode.

## Grants

Stored in `usr/state/plugin_grants.json`:

```json
{
  "my_plugin": {
    "fs.write.workdir": {"granted_at": "2026-11-04T17:00:00Z", "source": "user-consent"}
  }
}
```

API (`/api/plugin_capabilities`, auth + CSRF like other APIs):

```bash
# status for every plugin, plus the mode
curl -s "$BASE/api/plugin_capabilities" -H "X-CSRF-Token: $TOKEN"

# one plugin
curl -s "$BASE/api/plugin_capabilities?plugin=my_plugin" -H "X-CSRF-Token: $TOKEN"

# grant / revoke
curl -s -X POST "$BASE/api/plugin_capabilities" -H "X-CSRF-Token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"plugin":"my_plugin","grant":["llm.call"],"revoke":["fs.write.any"]}'
```

Python: `helpers.plugin_capabilities.grant(plugin, capability)` /
`revoke(...)` / `grant_status(plugin)`.

## Enforcement points

| file | call |
|---|---|
| `helpers/files.py` | `write_file`, `write_file_bin`, `write_file_base64`, `move_file`, `delete_file`, `create_dir` |
| `helpers/secrets.py` | `read_secrets_raw`, `load_secrets`, `save_secrets`, `save_secrets_with_merge` |
| `helpers/litellm_transport.py` | `completion`, `acompletion`, `responses`, `aresponses` |
| `helpers/plugins.py` | `uninstall_plugin`, `delete_plugin` |

Every decision appends a JSON line to `usr/state/plugin_audit.jsonl`
(`ts`, `plugin`, `capability`, `decision`, `evidence`, `target`), rotated at 4 MB.
Identical decisions are de-duplicated for 60 s per process to keep the file small.

## Inferring And Diffing

`plugin_capabilities.infer_capabilities(plugin_dir)` scans sources and suggests
declared needs (evidence, not authority). `capability_diff(plugin)` shows
`declared`, `granted`, `new` (would be requested), `removed` and whether the
manifest is still legacy. Both are exposed as `scripts/plugin_admin.py infer|diff`
and `/api/plugin_admin`.

## Rollout recipe

1. Restart with `A0_PLUGIN_GATE=shadow` (default).
2. Use the instance normally for a few days.
3. Read `usr/state/plugin_audit.jsonl` and add the capabilities each plugin
   actually uses to its manifest.
4. Grant them (`/api/plugin_capabilities`) with `source: user-consent`.
5. Flip to `A0_PLUGIN_GATE=enforce`. Expect plugins with undeclared needs to fail
   with `PluginCapabilityDenied`; the audit log names the missing capability.

## Limits

- Not a sandbox: direct `os`/`subprocess`/`requests` calls bypass the gate. Real
  containment would require running plugins in a subprocess with OS-level policy.
- Attribution relies on Python frames; code executed through `exec` with a
  synthetic filename is attributed only if the filename looks like
  `usr/plugins/<name>/...`.
- `webui.inject` and `history.mutate` are reserved ids; enforcement for those
  surfaces is planned (phase 2) and currently only audited.
- `tools.override` is audited when a plugin's `tools/<name>.py` collides with a
  bundled `tools/<name>.py` during discovery. That check never raises (a load-time
  denial would hide the plugin); it records `allow`/`deny` with the colliding name.

## Implementing agent plugin authoring

`helpers/plugin_scaffold.py` + `scripts/new_plugin.py` generate a valid plugin
tree (manifest with capabilities, lifecycle hooks, tool + prompt, extension and
WebUI stubs, API handler, test):

```bash
python scripts/new_plugin.py --name my_plugin \
  --description "What it does." \
  --capabilities fs.write.workdir,llm.call \
  --tool my_tool --hook monologue_end --webui message_rendered \
  --api my_plugin_status
# or from JSON (agents)
python scripts/new_plugin.py --spec /tmp/plugin.json --target usr
```

Agents can also POST the same spec to `/api/plugin_scaffold`
(`{"name": "...", "tools": [...], "hooks": [...], "capabilities": [...]}`).

## Files touched by this change

- `helpers/plugin_capabilities.py` — registry, attribution, grants, audit
- `helpers/plugin_scaffold.py` — plugin-tree generator
- `scripts/new_plugin.py` — CLI wrapper
- `api/plugin_capabilities.py` — inspect/grant/revoke
- `api/plugin_scaffold.py` — create a plugin from JSON
- `helpers/files.py`, `helpers/secrets.py`, `helpers/litellm_transport.py`,
  `helpers/plugins.py` — enforcement (see table above)
- `helpers/plugins.py` — manifest metadata now surfaces `capabilities`
- `tests/test_plugin_capabilities.py` — attribution, grants, audit, both modes,
  file-write gating, scaffold contract

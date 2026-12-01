# Cross-harness MCP tools

`scripts/a0_mcp_server.py` exposes four capabilities that all three harnesses need,
so they stop being re-written per harness:

| tool | purpose |
|---|---|
| `repo_map` | token-budgeted symbol outline (`map` / `symbols` / `find`) |
| `apply_patch` | validated search/replace edits, atomic per file, `dry_run` |
| `verify` | capture a failing reproduction (`start`), re-run it (`check`), `list` |
| `failure_audit` | cluster failed tool calls across `usr/chats/*/turn-journal.jsonl` |

Run it with the Agent Zero venv (it imports `helpers.tokens` for budgeting):

```bash
/home/walos/G/work/agent-zero-native/.venv/bin/python \
  /home/walos/G/work/agent-zero-native/scripts/a0_mcp_server.py
```

## Registered here

- **Agent Zero** — `usr/settings.json` → `mcp_servers` (JSON string):
  ```json
  {"mcpServers": {"a0-tools": {"command": ".../.venv/bin/python",
    "args": [".../scripts/a0_mcp_server.py"], "cwd": ".../agent-zero-native"}}}
  ```
  Verified live: `POST /api/mcp_servers_status` → `a0_tools`, `connected: true`, `tool_count: 4`.
- **OMP** — `~/.omp/agent/mcp.json` → `mcpServers.a0-tools` (same command/args, no `cwd`).
  Takes effect on the next OMP session.

## Not applied (needs your call)

**Hermes** — add to `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  a0-tools:
    command: /home/walos/G/work/agent-zero-native/.venv/bin/python
    args: [/home/walos/G/work/agent-zero-native/scripts/a0_mcp_server.py]
```

The gateway must be restarted to load it, which interrupts live sessions — so it is
documented, not applied. Edit `config.yaml` with a YAML parser (load → mutate → dump →
re-parse), never by hand: a previous hand-edit left `Missing closing 'quote at line 270`.

## Integration test

`mcp.client.stdio` + `ClientSession`: `initialize` → `tools/list` (4 tools) → `repo_map`,
`verify start/check`, `failure_audit`, `apply_patch` all returned expected output; the
patch tool created the probe file.

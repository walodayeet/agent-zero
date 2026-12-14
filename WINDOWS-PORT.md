# Windows handoff — core Agent Zero only

This is for a new user. Do **not** copy `usr/plugins` or install the Jev, Mnemosyne,
Vault, Bitwarden, Caveman, or other custom plugins from this development machine.

The Windows port covers only changes in the Agent Zero code tree:

- `agent.py`
- `helpers/` (lazy chats, lazy UI, metrics, journal, tool runtime, settings, extension timeout)
- `models.py`
- `run_ui.py`, `initialize.py`
- `extensions/python/...`
- `prompts/`, `webui/`
- bundled `plugins/` source (including `_model_config`)
- `run-baremetal.ps1`, `install-baremetal.ps1`

## What to copy
Copy the repository **without** the data directory:

- Keep: `agent.py`, `helpers/`, `models.py`, `webui/`, `prompts/`, `plugins/`,
  `agents/`, `run_ui.py`, `initialize.py`, `requirements.txt`,
  `pyproject.toml`/lockfiles if present, installer/launcher files.
- Exclude: `usr/` (chats, plugins, tokens, databases, settings, logs),
  `.venv/`, `tmp/`, `plans/`, local benchmark scripts.
- The Windows checkout should start with an empty `usr/`; the launcher creates
  its folders.

## Windows setup
1. Install Python 3.12 and `uv`.
2. In PowerShell:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install-baremetal.ps1
   .\run-baremetal.ps1
   ```
3. Open `http://127.0.0.1:5000`.

   Add `-HostAddr`, `-Port`, `-AuthLogin`/`-AuthPassword` to bind elsewhere or
   require a login.

### Autostart and watchdog (opt-in; mutates the user profile)
`-RegisterTasks` is not part of the default setup. It changes persisted state:
- writes `A0_HOST` and `A0_PORT` as **User** environment variables;
- registers Scheduled Tasks `AgentZeroServer` (AtLogOn) and `AgentZeroPerf`
  (every 5 minutes);
- may require an elevated PowerShell, depending on policy.

Run it deliberately when you want autostart:
```powershell
powershell -ExecutionPolicy Bypass -File .\install-baremetal.ps1 -RegisterTasks
```
Without it, nothing is auto-started and `scripts\ensure-a0.ps1` reports the
missing `AgentZeroServer` task instead of starting the server.

The installer downloads and executes the official uv installer
(`https://astral.sh/uv/install.ps1`) only when `uv` is not already on PATH. The
Windows port changed the fetch to `Invoke-WebRequest` so Windows PowerShell 5.1
hands script text to `Invoke-Expression` instead of a byte array; the
download/execute behavior is the same as the original bootstrap. The remote
script's own actions are outside this repository; review it first if your
environment requires that.

### Installer side effects (independent of `-RegisterTasks`)
- When 7-Zip is found under `Program Files`, the installer adds it to the
  **User** `PATH` (persistent; installer lines around 186-197). This happens
  regardless of `-RegisterTasks`.
- The uv bootstrap downloads and executes the official installer only when `uv`
  is absent, as described above.

## Native smoke (read-only, sterile copy)
The smoke script ships with the port artifacts, not inside the checkout. Copy
the supplied `windows-native-smoke.py` (from the port's `review` artifact
directory) into the sterile checkout root, then run:

```powershell
.venv\Scripts\python.exe .\windows-native-smoke.py --repo .
```

The script exercises native argv parsing, PowerShell 5.1 AST parsing, and the
PowerShell Python/Node commands. It does not run the installer, touch user data,
or download anything.

`run-baremetal.ps1` enables lazy WebUI loading (`A0_LAZY_WEBUI=1`) and otherwise
uses stock Agent Zero settings. No custom plugin dependencies are installed.

## Intentionally not included
- Jev toolkit/routers, Mnemosyne provider, Vault/Bitwarden plugins, caveman,
  Evey verification, output limiter, time hooks, Herdr, curator, Nerve.
- Hermes databases, Vault tokens, Bitwarden sessions, TypeSafe keys.
- Any `usr/plugins` directory from the development machine.

## Status
The stock Agent Zero tree was smoke-tested on Windows 11 26200 (see HANDOFF.md):
install, startup, WebUI, the settings modal, and a real chat turn through a local
OpenAI-compatible gateway all worked. THIS reduced export has been reviewed for
code-level portability but has **not** been executed on Windows; the Linux suite
and a live instance were used for verification of the shared code.

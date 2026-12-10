# Agent Zero DOX

## STOP — delegate to the fleet first

**Before any multi-file work on this repo, `hc ls` and hand the task to the fleet.**
Doing it inline is the failure the user has corrected four times.

```bash
hc ls                                  # live truth; addresses die between sessions
hc get t1c                             # confirm idle before sending
hc send t1c "TASK: <brief>"            # pastes AND presses Enter
```

Rules that are not optional:

- **2+ files, measurement, or research → fleet.** Inline only for a single-file
  single-step edit, and say why in the reply.
- **`hc send` never goes into a `working` terminal** — check `hc get` first.
- **Blocks belong to one owner.** Assign files explicitly in the brief.
- **Brief must carry:** absolute cwd, files owned, measured numbers (not
  adjectives), the acceptance command, the gate command, and the hard constraints
  below.
- **A worker saying "fixed" is not proof.** Verify it yourself before reporting.
- **Flags go to `hc run`, never `omp`**: `hc run --bg --name X --cwd DIR omp`.
- **Write findings to a file** (`/home/walos/tmp/<TREE>-findings.md`). A file
  survives a killed terminal; a terminal does not.
- **`hc get <t>` prints `cwd`; a worker is fixed to the tree it was spawned in.**
  Sending a task for this tree to a worker in another tree edits the wrong repo.
- **Check the path exists and is tracked** (`git ls-files <path>`) before naming it
  in a brief. Under `usr/**` is gitignored user data — propose in `/tmp`, don't edit.

Full topology, lifetime cascade, and memory limits: `## FLEET` below and
`/home/walos/tmp/FLEET-TOPOLOGY.md`. Skill: `a0-mandatory-fleet-delegation`.

## Read First

- `CONTEXT.md` — live runtime configuration, non-negotiable rules (never `git checkout HEAD -- <file>`
  on this dirty tree; recover from omp session artifacts), invariants, and the open/unverified list.
- `HANDOFF.md` — per-pass history (thirty-five passes).
- `docs/session-analysis.md` — per-window analysis of the whole 2026-10-21 → 11-10 working session.

## Skill Pack (operating procedure)

- `usr/skills/a0-*` and `usr/skills/agent-zero-*` carry the Agent Zero working skills, installed from the omp
  managed-skill library (113 skills). They are the procedure for this fork, not optional reading.
- `usr/prompts/agent.system.skills.md` overrides the shipped skills prompt and tells the agent it runs **inside**
  that pack: `skills_tool` search → `load` → follow the steps, then name the skill in the report.
- Each skill records a defect that was actually measured on this host, including why the obvious fix failed.
  When current code and a skill disagree, the code wins — correct the skill in the same change.
- Cost note: the catalog lists names only once it exceeds `A0_COMPACT_SKILLS_AT` (default 30); the full pack adds
  ~8.3k characters (~2.1k tokens) to the system prompt, cached across calls.

## Purpose

- Own project-wide engineering rules and the top-level DOX index.
- Keep detailed contracts in the closest applicable child `AGENTS.md`.

## Project

- Stack: Python 3.12+ framework, Python 3.13 agent execution runtime, Flask, Alpine.js, LiteLLM, and Socket.IO. Docker uses Tuxee with the official Python image's global environment.
- Start the WebUI with `PYTHONDONTWRITEBYTECODE=1 python run_ui.py`; discover its URL from startup output, Docker mappings, or explicit configuration rather than assuming a port.
- Run the full test suite with `pytest` or a focused file with `pytest tests/test_name.py`.
- Human-facing documentation lives in `README.md` and `docs/`.

## Root Ownership

- `agent.py` owns `Agent`, `AgentContext`, and loop data.
- `Agent.hist_add_message` updates `AgentContext.last_message`, the activity timestamp used by snapshots and chat persistence; `created_at` remains unchanged. Context initialization preserves an explicitly supplied activity timestamp across greeting/history hooks.
- `Agent.hist_add_ai_response` owns Responses-API state advancement: it calls `_remember_llm_result_state` internally. Model turns pass an `LLMResult`; omitted results and legacy positional string IDs use the non-LLM sentinel. Callers must not invoke `_remember_llm_result_state` manually.
- Prepared local Responses input may project intact native history through `helpers/responses_history.py`; retain original Chat/fallback messages, current protocol/extras, summaries and masking. Durable capability metadata stores only a stable-prefix digest for eligibility; per-turn extras snapshots live separately in result metadata and count toward Responses history compression.
- `Agent.call_chat_model_turn` builds native function tools only when the chat model's `a0_api_mode` selects Responses; Chat Completions turns pass an empty tool list and name map, since that transport drops them.
- Native Chat Completions turns skip the JSON `response_stream` parser entirely: commentary streams into the answer bubble via `Agent._native_commentary_append`, and `_40_native_thoughts` builds the step detail from the completed `function_calls` (tool name, arguments, canonical JSON). `tools/response.py` always writes the final answer text into that bubble and expands `§§include(path)` because the stream include-alias hook never runs for native turns. Provider tool arguments wrapped one level deep in `tool_args`/`args` are unwrapped by `helpers.llm_result.parse_arguments`.
- Native function calls use canonical call content for history and combine public response text with calls for repeat comparison. The canonical history content passes through the normal history template/masking hook; provider output metadata remains intact.
- `initialize.py` owns framework initialization. Memory vector-store preload remains deferred to first use: `Memory.get_by_subdir()` performs synchronous disk/hash/model work and is not single-flight with first-turn `Memory.get()`, so startup must not invoke it until both paths share a thread-safe initializer.
- `models.py` owns model-provider configuration and LiteLLM integration. `get_api_key_raw()` reads the stored key or key list for settings/editing; `get_api_key()` selects a runtime key and runs provider extension hooks. LiteLLM and the OpenAI SDK are imported lazily (`models._litellm()`, `helpers/litellm_transport._litellm()`) because their import was ~2.5s of the framework's cold-start import; `turn_off_logging()` still runs at import.
- The bundled local encoder is the checksum-pinned all-MiniLM-L6-v2 ONNX pipeline in `helpers/local_embeddings.py`; our `helpers/onnx_embeddings.py` remains the alternate path. Build/setup prepares assets explicitly; inference is offline. Other local models or inference-changing kwargs fail explicitly until separately validated. Keep logical provider/model/cache identity only with persisted-index parity evidence. Source upgrades retain old optional packages/cache for private consumers and rollback; rebuilt images omit them.
- Local embeddings load only on an embedding cache miss, not when importing `models`. `run_ui.init_a0` starts deferred preload before chat restoration and returns a completion callback so its end hooks (including watchdog registration) overlap warmup. `run` invokes that callback, which blocks for `runtime.get_preload_wait_seconds()` — 10s by default, overridable with `A0_PRELOAD_WAIT`; the bare-metal launchers export 0 — before starting MCP and the job loop, then HTTP. Chat restoration and extension hooks are outside this wait limit. Timeout leaves preload running, so a first chat can still wait for an uncached model. Waiting is best-effort: timeout or task failure does not prevent HTTP startup. Initialization hooks may disable preload or suppress completion; disabled preload still allows MCP/jobs, while a skipped initializer skips them. `preload.py` constructs the configured local embedding model in a worker thread; it must not import unused speech runtimes or block the shared background event loop.
- `models._merge_provider_defaults` merges YAML-declared `extra_body` defaults with legacy top-level values for those declared fields and explicit nested overrides, in that order; unrelated kwargs and original-provider API-key selection remain intact.
- `models.apply_rate_limiter` skips token counting and returns no limiter when all request, input, and output limits are unset; any configured limit retains normal accounting.
- `update_reqs.py` preserves platform-specific requirement lines and reads installed versions through standard-library `importlib.metadata`; it must not require the retired Torch-transitive setuptools/pkg_resources.
- `requirements.txt` is the single root application/test/tooling manifest; plugin sandbox manifests remain independent. It includes HTTPX's SOCKS extra for framework clients before plugin setup. Our fork keeps its fat dependency list with v3's pinned versions; source-only upgrades retain unused optional packages for private consumers; rerun the root install to obtain consolidated test tooling, and use a fresh environment or image to omit retired packages.
- LiteLLM and OpenAI pins receive explicit review. Docker builds and source-update migration use the glibc wheel hashes in `docker/litellm-constraints.txt`. Framework chat and prompt APIs use `langchain-core`. Retain shared dependency security floors and verify upgrades with installed-SDK HTTP tests in `tests/test_litellm_sdk.py` using the framework runtime.
- Native agent-turn response callbacks may receive a display-only commentary preview as their full text; legacy callbacks, accumulated model output, usage and native dispatch retain the original text and result metadata.
- `run_ui.py` is the WebUI entry point.
- `helpers/socket_api.py` owns the local Unix socket transport; `helpers/ui_server.py` binds its lifetime to ASGI startup/shutdown. Core handlers live in `socket/`, plugin handlers in `<plugin>/socket/`; keep root `socket/` without `__init__.py` so Python's standard library remains importable.
- `run_tunnel.py` is only a native sleep compatibility shim for old images until startup migration removes their Supervisor entry; Remote Control implementation and dependencies belong to `plugins/_tunnel/`.
- `pytest.ini` and root `conftest.py` own test discovery: `tests` and `plugins` testpaths with importlib import mode, `tests/` importable for sibling test imports, and handler modules named like tests kept out of collection.
- `prepare.py` migrates and loads legacy `.env` configuration before writing the root password through lightweight `helpers.runtime`, without importing settings or the model stack; `helpers/migration.py` owns preservation of existing files and symlink handling.
- `Dockerfile` builds the local and published Agent Zero image. `DockerfileLocal` must remain compatible with the contracts under `docker/`.
- Runtime or user state under `usr/`, `sandboxes/`, and `tmp/` is intentionally outside tracked DOX unless the user explicitly asks otherwise.

## v3 Subsystems

- Local socket API: `helpers/socket_api.py` plus `socket/` handlers give local clients a Unix-socket JSON transport alongside HTTP/WebSocket. `helpers/ui_server.py` binds its lifetime to ASGI startup/shutdown; plugin handlers live under `<plugin>/socket/`.
- Sandboxing: `plugins/_sandboxing` runs named OCI filesystems through patched PRoot with separate Linux users and file-level copy-on-write; no Docker child containers, Docker socket, SSH, nested daemon, or KVM. `code_execution_tool` and terminal sessions select a destination (`default`, a named sandbox, `local`, or a connected `host`), and session ids are isolated per destination.
- Remote control: `plugins/_tunnel` owns on-demand providers, sandbox installers, and settings. `run_tunnel.py` stays a sleep shim for old images only.
- Search: `plugins/_searxng` installs its CLI on demand in a sandbox and reports status process-safely.
- Plugin sandbox requirement: plugin-owned Python, Node, and native packages, heavy inference, and browser/document/media workers belong in guest sandboxes, not root requirements or global installs. Keep thin tools, hooks, configuration, and authenticated API/UI adapters in the framework; `hooks.py` still runs in the framework's global Python environment, so sandboxing workers does not isolate plugin hooks. Document any main-environment dependency in the plugin README.

## Project-Wide Contracts

- Import `AgentContext` and `AgentContextType` from `agent`, not `helpers.context`.
- Never commit secrets, `.env` files, API keys, tokens, or private user data.
- Preserve authentication and CSRF protections.
- Use Linux paths and commands in examples.
- When a live Dockerized Agent Zero target is explicitly named, verify that exact runtime instead of assuming a fixed localhost port.
- Target a freshly pulled image for the v3 beta. Use the current API contract directly and describe setup or permission failures in terms of the action the user can take.
- Message-loop completion requires an explicit response-tool call with `break_loop`. Free text in either transport remains generation thoughts and silently continues; never synthesize a response-tool call from prose. Malformed tool intent keeps its repair path.
- Reuse the startup-preloaded local embedding model for matching runtime configurations; wrappers retain their own rate-limit configuration while sharing the underlying inference model.
- Embedding wrappers expose batch-shaped `embed(inputs)` for provider-ready inputs; keep `embed_documents` and `embed_query` as LangChain compatibility adapters.
- Embedding requests never forward the chat-only `a0_api_mode` control to providers.
- Prompt Markdown may retain fenced JSON examples for readability; final system-prompt rendering removes only their JSON fence markers before model calls and preserves non-JSON fences.
- System section owners register request-only alternatives with `helpers.responses_tools`; `helpers.responses_history` owns their per-build state and prepared-history capture in existing loop parameters. Responses applies them to copied input, preserving original Chat/fallback messages and stored history.
- Copy live core-plugin changes back into tracked source under `plugins/`.
- `helpers/ui_server.WsgiTextGzip` gzips compressible Flask responses (the Starlette `GZipMiddleware` does not see mounted Flask bodies); pass-through covers non-200, HEAD, Range/206, `text/event-stream`, already-encoded responses, and non-text types.
- `/mcp` and `/a2a` are mounted through `helpers/ui_server.LazyAsgiApp`, which imports and constructs their proxies on the first request so FastMCP stays out of startup; the virtual-desktop ASGI hook reuses `mcp_asgi_app`/`a2a_asgi_app`/`gzip_asgi` and must keep doing so.
- Develop new custom plugins under ignored `usr/plugins/`; tracked bundled plugins live under `plugins/`.
- Use the framework runtime for backend and plugin-hook verification, not the separate agent execution runtime. In Docker, use the global `/usr/local/bin/python` runtime for framework, plugin-hook, and local agent-code verification.
- Production Python entrypoints use installed dependencies directly. Install root `requirements.txt` during image build or local setup; do not add dependency graph activation to application imports.
- Dependency changes must cover both image installation declarations and existing self-updated instances. Use startup migrations for core dependencies and the owning installation hooks for plugin dependencies.

## Permissions

Allowed without asking:

- Read repository files.
- Update files under `usr/`.

Ask before:

- Installing dependencies.
- Deleting core files outside `usr/` or `tmp/`.
- Modifying `agent.py` or `initialize.py`.
- Creating commits or pushing branches.

## DOX Workflow

- `AGENTS.md` files are binding contracts for their subtrees.
- Before editing, read this file and every `AGENTS.md` on the path to each target; the closest contract controls local details without weakening parent rules.
- Keep work understandable from the applicable DOX chain. Put project-wide rules here and concrete ownership, workflows, inputs, outputs, side effects, and verification in child docs.
- Create a child `AGENTS.md` only for a durable boundary with distinct ownership or workflow.
- Child docs should use: Purpose, Ownership, Local Contracts, Work Guidance, Verification, and Child DOX Index.
- After every meaningful change, re-check the affected paths, update the closest owning docs and indexes, remove stale guidance, and run relevant verification.
- Do not document ignored `usr/` or `tmp/` changes unless explicitly requested.
- Keep DOX concise, current, operational, and free of diary entries or duplicated parent guidance.

## Child DOX Index

| Child | Scope |
| --- | --- |
| [.github/AGENTS.md](.github/AGENTS.md) | GitHub Actions workflows and release automation scripts. |
| [agents/AGENTS.md](agents/AGENTS.md) | Bundled agent profiles, profile-local prompts, and tools. |
| [api/AGENTS.md](api/AGENTS.md) | HTTP API and WebSocket handler entry points. |
| [conf/AGENTS.md](conf/AGENTS.md) | Repository-shipped configuration defaults and templates. |
| [docker/AGENTS.md](docker/AGENTS.md) | Docker build contexts, images, compose files, and runtime layout. |
| [docs/AGENTS.md](docs/AGENTS.md) | Human-facing documentation and screenshots. |
| [extensions/AGENTS.md](extensions/AGENTS.md) | Backend and WebUI lifecycle extensions. |
| [helpers/AGENTS.md](helpers/AGENTS.md) | Shared backend utilities and runtime services. |
| [knowledge/AGENTS.md](knowledge/AGENTS.md) | Built-in agent self-knowledge. |
| [lib/AGENTS.md](lib/AGENTS.md) | Lightweight browser-side helpers outside the WebUI bundle. |
| [plugins/AGENTS.md](plugins/AGENTS.md) | Bundled system plugins and custom-plugin architecture. |
| [prompts/AGENTS.md](prompts/AGENTS.md) | Core prompt templates. |
| [scripts/AGENTS.md](scripts/AGENTS.md) | Repository maintenance scripts and automation inputs. |
| [socket/AGENTS.md](socket/AGENTS.md) | Local Unix socket JSON handlers and invocation contracts. |
| [skills/AGENTS.md](skills/AGENTS.md) | Bundled Agent Zero skills. |
| [tests/AGENTS.md](tests/AGENTS.md) | Pytest regression and contract tests. |
| [tools/AGENTS.md](tools/AGENTS.md) | Core agent tool implementations. |
| [webui/AGENTS.md](webui/AGENTS.md) | Alpine.js WebUI shell, components, JavaScript, CSS, and assets. |

Intentionally unindexed local or generated roots:

| Path | Reason |
| --- | --- |
| `.conda/`, `.venv/` | Local Python environments. |
| `.pytest_cache/`, `__pycache__/` | Generated test and bytecode caches. |
| `.vscode/`, `.windsurf/` | Editor-local configuration and assistant metadata. |
| `sandboxes/` | Private sandbox images and guest runtimes, excluded from Git and the Docker build context. |
| `tmp/` | Ignored runtime caches, uploads, and generated work. |
| `usr/` | Ignored local user data, settings, plugins, chats, and workdirs. |
| `python/` | Generated or legacy runtime mirror; current source is in root modules and tracked source directories. |

## Fleet First (detail — the rule itself is at the top of this file)

The user has asked four times why work happens inline. The short rule is at the
top; this section keeps the mechanics.

At the start of **every** turn:

```bash
hc ls        # what exists; state is stale across sessions, re-read it
hc get <t>   # confirm a specific terminal is idle before sending
```

Then reuse an idle fleet, or build one with `hc run --bg --name X --cwd DIR omp`, and brief workers
with: absolute cwd, exact files owned, measured numbers, the acceptance command,
the gate command, and the hard constraints below. One owner per file.

`hc send <t> "…"` pastes **and** presses Enter — never send into a `working`
terminal. `hc wait <t>` instead of polling.

Do work inline only when it is a single-file, single-step fix, and say why.

Skill: `a0-mandatory-fleet-delegation`.

## FLEET — check it, do not assume it

**Always start with `hc ls`.** Terminal addresses do not survive a session, and
this project has already had a turn send into a dead address. Never trust a
table over the live output.

Live at the time of writing (re-verify before use):

| Tier | Terminal | Tree |
|---|---|---|
| top | `t11` | orchestrator (the only `die_with_parent=false` anchor) |
| 2 | `t1c` az-win-lead | `/home/walos/G/work/a0-win-port` (branch `windows`) |
| 2 | `t1d` az-v3-lead | `/home/walos/G/work/a0-v3-port` (branch `port/v3`) |

Tier-1 workers for the live tree are **retired, respawn on demand** — do not
assume `t14`–`t18` exist:

```bash
hc run --bg --name az-orch --cwd /home/walos/G/work/agent-zero-native omp
hc run --bg --name az-w1   --cwd /home/walos/G/work/agent-zero-native omp
```

Full map and the findings log: `/home/walos/tmp/FLEET-TOPOLOGY.md`.

**Flags go to `hc run`, never `omp`**: `hc run --bg --name X --cwd DIR omp`.
Trees must never cross-edit.

**Three hard limits on this host** (measured):

- **Lifetime cascade.** `hc run` defaults to *die-with-parent*, and it cascades
  the whole chain: `t11` → lead → worker. A lead or orchestrator exit kills every
  descendant mid-edit. `--outlive-parent` protects a worker from its lead, but
  nothing below `t11` survives `t11` exiting.
- **Memory.** A 17-pane fleet drove swap to 99.4% (81 MB free of 12.5 GB) while
  holding the live agent. One heavy command per tree at a time; never two
  `pytest`/`pip` runs concurrently; kill finished children before spawning more.
  Never restart zram (orig 8.2 GB > MemFree).
- **PowerShell.** `pwsh` is not on PATH and the Arch package is AUR, but a
  **portable PowerShell 7.7 lives at `/tmp/pwsh`** and needs no root. Use it for
  real `Parser::ParseFile` checks and for executing extracted blocks with stubbed
  Windows cmdlets (skill: `verify-powershell-on-linux`). A 7.7 pass is evidence,
  not proof of **5.1** acceptance, and kernel-level behaviour (`Register-ScheduledTask`,
  Task Scheduler process-tree lifetime, `robocopy` on NTFS) stays
  **UNVERIFIED-ON-WINDOWS**.

## Driving a terminal

```bash
hc ls                     # live truth; addresses do not survive sessions
hc get <t>                # confirm idle before sending
hc send <t> "BRIEF…"      # pastes AND presses Enter; never into a `working` terminal
hc keys <t> enter         # if the message lands unsubmitted in a collapsed box
hc wait <t>               # instead of polling
hc read <t>               # screen + history
```

Brief template: absolute cwd, exact files owned (one owner per file), measured
numbers, the acceptance command, the gate command, and the hard constraints
(`usr/**` gitignored, never `git checkout HEAD --`, never touch user chats,
never restart `:5011`, never commit).

**Do not do fleet-sized work inline.** The user has asked for this repeatedly.

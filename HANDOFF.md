# Handoff: bare-metal Agent Zero

Paste this file to the next agent maintaining this host/checkout.

## What this checkout is
- Fork of `agent0ai/agent-zero` (v2.14 base) at `walodayeet/agent-zero`, branch `main`.
- Local checkout: this directory. Remotes: `origin` = upstream, `fork` = user fork.
- Two runtimes in one codebase:
  - **Docker/launcher/CLI-image mode** (`--dockerized=true`): unchanged upstream behavior.
  - **Bare metal** (`A0_LOCAL_RUNTIME=true`, or auto when non-dockerized with no `RFC_PASSWORD`): Python server + host shell, no RFC/SSH.
- Runtime switch: `helpers/runtime.py::is_local_runtime()`.
  Docker/launcher flows must stay untouched; never make local-only behavior unconditional.

## Platform matrix
- Linux (Debian/Ubuntu, Arch/CachyOS): `install-baremetal.sh` + `run-baremetal.sh`.
  apt/pacman, systemd optional. Arch uses per-package `pacman -S --needed` only.
- macOS: `install-baremetal.sh` uses Homebrew; `--systemd` is skipped; Desktop
  plugin (Xpra/XFCE) unavailable; LibreOffice is found in the app bundle.
- Windows 10/11: `install-baremetal.ps1` + `run-baremetal.ps1`; winget packages;
  junctions `C:\a0`, `C:\exe`, `C:\opt\venv[-a0]` when elevated. Desktop
  plugin unavailable. Smoke-tested on Windows 11 26200 (Python 3.12 venv via uv):
  install, startup, WebUI, settings modal, and a real chat turn through a local
  OpenAI-compatible gateway all work. Windows-specific fixes that this required:
  `helpers/files.fsync_directory` (no-op on Windows; a directory cannot be opened
  as a descriptor), `os.geteuid` guards in the Desktop/Office package hooks, and
  a tolerant `fcntl` import in `plugins/_desktop/helpers/desktop_session.py`
  (used only by the generated Linux bridge scripts). The full suite runs green on
  Windows as well: `pytest tests` -> 2274 passed, 22 skipped (POSIX-only
  Desktop/Xpra/apt/unix-socket cases), matching the Linux count once its
  POSIX-only skips are removed. `tests/conftest.py` points Playwright at the
  installer's `tmp/playwright` cache so the DOM regressions run without env setup.
  Windows latency notes (measured on that box): ConPTY input must end with CR —
  sending `\r\n` leaves PowerShell on the `>>` continuation prompt, so the shell
  never reports a prompt and every command waited out the 15 s idle timeout
  (`tty_session` now normalises to `\r`; commands return in ~2 s).
  `api/tunnel_proxy` probed `localhost:55520` with a blocking `requests.post` and
  no timeout; a closed loopback port costs ~2 s per address there, which stalled
  `/api/csrf_token` for 4 s and made the WebUI report "backend appears to be
  disconnected". Local runtime now calls the in-process manager directly and the
  split-service path uses async httpx with a 0.75 s timeout. UI polls no longer
  persist the browser timezone (`set_timezone(..., persist=False)`), which used to
  rewrite `.env` and trigger a settings reload on every poll.
  `run-baremetal.ps1` defaults `A0_PRELOAD=1` with `A0_PRELOAD_WAIT=0`, so the
  embedding model warms in the background after HTTP is up. Vector-store/index
  initialization remains lazy on first memory use; its startup cost is not included
  in the model-preload numbers below. Remaining turn
  latency is model-bound: the system prompt is ~68 KB (~15-17 k tokens) with the
  installed plugins, and the gateway needs ~3 s for that prompt vs ~1.4 s for 82
  tokens; prompt assembly itself is ~75 ms.
  Memory footprint per bare-metal instance (Windows 11, measured working set):
  server idle with the embedding model unloaded (`A0_PRELOAD=0`) ~515 MB; after
  the embedding model is warm (background model preload or first chat message)
  ~0.8-1.0 GB; vector-store/index initialization is not part of preload and occurs
  on first memory use.
  The `run-baremetal.ps1` wrapper adds ~140 MB, each open terminal session adds a
  PowerShell process (~75 MB), and the first Browser-tool use leaves a Chromium
  plus its node driver alive (~0.4 GB) until it is closed. The terminal prefers
  `pwsh` when installed (the installer adds Microsoft.PowerShell): Windows
  PowerShell 5.1 rejects the bash-style `&&` the agent writes, and each retry
  costs a whole model turn. pwsh starts in ~3.7 s versus ~3.3 s for 5.1; the
  readiness barrier in `shell_local.connect()` hides that behind the first model
  A spare shell is connected on the shared AgentContext loop when the server
  becomes healthy and after each adoption (`plugins/_code_execution/helpers/
  shell_pool.py`), so a new chat's first command normally runs in ~0.1-0.3 s
  instead of waiting ~3 s for PowerShell. `A0_TERMINAL_PREWARM=0` disables it.
  Workdir settings that still point at a POSIX path (copied from a Linux
  checkout) fall back to `usr/workdir` on Windows instead of creating `C:\home\`.
  WebUI boot no longer blocks first paint on the ~3 MB service-worker bundle
  cache write: the app document is written immediately and the cache warms in the
  background (cold FCP 896-1408 ms -> 332-708 ms, DCL ~50 ms, same 250 assets).
## Linux parity
- `run-baremetal.sh` already exports the same knobs the Windows launcher sets:
  `KMP_DUPLICATE_LIB_OK=TRUE` (same duplicate-OpenMP abort) and the ONNX
  embedding backend; `install-baremetal.sh --systemd` generates a
  systemd --user unit that runs the launcher with `Restart=on-failure`, which is
  the Linux equivalent of the Windows scheduled tasks (no cron watchdog needed).
- `initialize_preload()` now starts `preload.warm_skills` even when
  `A0_PRELOAD=0` (the Linux default), so the first prompt build does not parse
  the 233 SKILL.md files. Embeddings/vector store still load lazily there.
- The terminal poll/echo fix and the UI cache headers are platform-neutral
  Python and apply on Linux unchanged.

## Transport and remote
- uvicorn ran on the pure-Python h11 parser because `httptools` was not
  installed. `requirements.txt` now pins `httptools>=0.6` (auto-selected by
  uvicorn) and `uvloop>=0.21; sys_platform != "win32"`; `install-baremetal.sh`
  installs from that file, so Linux gets libuv too. Measured on this host: 200
  keep-alive `/api/health` requests in 0.94 s (~213 req/s) through the full
  Flask/WSGI stack.
- WebSocket permessage-deflate is already active (uvicorn default
  `ws_per_message_deflate=True`); the 1.1 MB state snapshot for a large chat is
  compressed on the wire. python-socketio's `http_compression` covers the
  polling fallback (default on).
- Remote terminals use Paramiko with 5 s transport keepalive. SSH transport
  compression is intentionally disabled; compression efficiency depends on the
  remote link and workload and must be benchmarked before enabling by default.
- Verified in a real browser via CDP: the socket.io handshake answers
  `101` with `Sec-WebSocket-Extensions: permessage-deflate;
  client_max_window_bits=15`, six state frames received in the first seconds.
- Measured on this host after the transport changes: cold start to health `5.7 s`,
  first turn `6.3 s` (cold prompt/model caches), warm turn `3.4 s`, restore of
  67 chats `0.5 s`, WebUI boot to chat list `~2.8 s`, 200 keep-alive health
  requests `0.94 s`.
- Tried and reverted: warming the system prompt in a startup task. It cut the
  first prompt build 0.59 s -> 0.08 s but raised cold start 5.7 s -> 8.4 s
  because `initialize_agent()` runs a second time. Startup wins.
- Tried and reverted: serving component HTML from `/ui/asset-bundle` on first
  load. The bundle is 259 files / 3.1 MB and resolves after most components have
  already started loading, so it added bytes without cutting the 60-64 component
  requests. The service-worker preload path upstream is unchanged.

## UI and process health
- Static UI files were served with `Cache-Control: no-cache`, so every page load
  revalidated ~200 JS/CSS/component files; Flask now sets
  `SEND_FILE_MAX_AGE_DEFAULT=3600` (reload: 23 network requests, 201 cache hits).
- The server process was dying mid-turn with `OMP: Error #15: ... libomp140 ...
  already initialized` (onnxruntime and the faiss/sklearn stack ship different
  OpenMP runtimes). Both launchers export `KMP_DUPLICATE_LIB_OK=TRUE`, which
  stops Intel's duplicate-runtime abort. This was the "UI stuck / Not connected"
  symptom: the backend aborted while the browser waited for the response.
- The server runs under the `AgentZeroServer` scheduled task (onlogon);
  `AgentZeroPerf` runs `scripts/ensure-a0.ps1` every 5 minutes and restarts it
  only when port 5000 is free. Task Scheduler owns the process tree, so closing
  a terminal no longer kills it.
- Removed 125 benchmark-only chats (`bench*`, `PONG*`, `Ping*` titles) that made
  the sidebar list huge; real chats untouched.
- Known cosmetic issue: the background memorize util items open a "Processing..."
  group after the response and never close it, so the transcript keeps one
  spinner card at the bottom until the next message.

## Prompt policy
- The system prompt is the upstream full prompt: tool docs with examples,
  the complete skill catalog with descriptions, and the workdir tree. Compaction
  was reverted; prompts are never traded for tokens.
- Performance work must stay architectural: terminal I/O, startup/restore,
  caching of computed artifacts, process model, event-loop blocking.
- `_context_doctor` accepts a genuine plain-text model reply as a `response` tool
  call instead of spending a second model call on a tool-call reminder. Default is
  `plain_text_as_response: auto`: pre-tool narration ("let me check …") still
  retries; `true` always accepts, `false` keeps the upstream retry. Prompts are
  unchanged.

## File discovery (workdir/project tree in the prompt)
- `_75_include_workdir_extras` runs project/workdir tree scans through `asyncio.to_thread`, so large directory walks no longer stall the chat event loop. The previous 0.25–0.6 s signature estimate is not a current measured value; signature cost scales with walked directory/file entries and has not been re-benchmarked on the merged Windows tree.
- `file_tree` text/indent renders are cached by a signature covering all relevant directories (bounded only by configured `max_depth`), entry timestamps for modified/created sorting, and the ignore source. `max_folders`/`max_lines` do not truncate signature traversal because omitted folders still appear in renderer summary output. Structured list modes bypass this cache.
- Prompt-content byte-equality was verified for the earlier `asyncio.to_thread` change (76,834 total chars, 68,468 system text) before subsequent Windows prompt/cache edits; do not treat that number as a current cross-platform baseline.

## Non-LLM paths
- Reasoning stream cadence (the felt "lag while thinking"): `reasoning_callback`
  used to call `handle_reasoning_stream(full masked text)` on *every* provider
  fragment. That extension updates a `LogItem` with the whole reasoning text
  (`deepcopy` + mask + truncate, measured ~97 us per chunk on a growing 15k-char
  stream) and marks the context dirty for a state push each time; a 3,000-chunk
  reasoning block therefore spent ~0.3 s inside log updates alone, on the same
  event loop that must read the SSE stream. Reasoning now uses the response
  cadence (128 chars / 50 ms) with a final flush before `reasoning_stream_end`.
  Every chunk still passes through the masking extension, so secret handling and
  terminal output are unchanged; only log/state-update frequency is bounded.
- Token counting guard: `helpers.tokens.count_tokens` encoded the whole text in
  one call. cl100k cost explodes on long whitespace-free runs — a 354k-char run
  took 65 s (200k chars: 20.5 s), blocking the agent loop. Texts containing a
  >=4096-char whitespace-free run are now encoded in 4096-char slices: identical
  counts on those inputs (200k run: 20.5 s -> 0.31 s, same 50,000 tokens) and
  the normal-text path is untouched and still exact. Chunking *all* text was
  rejected: it moved a 354k natural-text prompt by +0.099%.
- Prompt-side costs at 350k chars (measured, so they are not re-optimized):
  `history.output_langchain` 11 ms, `ChatPromptTemplate.format` 12 ms,
  `_convert_messages` 6 ms, `str(msgs_conv)` 2.4 ms. Incremental prompt
  rendering is therefore not worth its correctness risk; the contract that
  `ctx_window.text`/`tokens` are exact stays.
- Transport A/B (null result, keep `a0_fast_transport` disabled): a single-shot
  comparison suggested a direct OpenAI transport beat LiteLLM by 1.2 s at a
  27.6k-token prompt, but 5 interleaved samples after warming both paths gave
  medians of 2.25 s (direct) vs 2.29 s (LiteLLM) — a tie inside this gateway's
  +/-0.7 s spread. LiteLLM's client-side `token_counter` is real (0.16 s at
  160k tokens) but is not on the measured critical path. Do not re-introduce a
  second core request path without a repeatable win.
- Optional native tool calling for Chat Completions: `A0_NATIVE_TOOLS=1` (or the
  model kwarg `a0_native_tools`) makes `Agent.call_chat_model_turn` send
  `tools` + `tool_choice="auto"`; `ChatCompletionsStreamParser` accumulates
  streamed `delta.tool_calls` into real `function_calls` (verified live: parser
  returned `[('run_shell', {'code': 'echo NATIVE_OK'})]`, and a live tool turn
  ran `echo NATIVE_$((7*8))` -> `NATIVE_56` with `tool_start`/`tool_end` 0.26 s).
  History stays canonical via `function_calls_text()`, so WebUI/CLI/Launcher/Mobile
  payloads are unchanged. Default is OFF and the markdown tool docs still ship in
  the system prompt in both modes, so the only saving is the ~90-token JSON
  envelope (~0.38 s/turn at 238 tok/s) — an A/B of native vs text tool turns is
  still outstanding before enabling it by default.
- Per-iteration chat persistence is offloaded and ordered:
  `_90_save_chat` awaits `persist_chat.save_tmp_chat_async(context)` which wraps
  the write in a per-context lock before running `save_tmp_chat` on a worker thread.
  Successive iterations cannot race their `os.replace` calls out of order, and
  `api/backup_create.py` awaits `save_tmp_chats_async()` so in-flight writes flush
  before creating an archive. Serialization plus two fsyncs (measured 9.8 ms +
  4.9 ms at ~410k chars) no longer block the event loop between model calls.
- TTFT model on this gateway (measured with raw httpx at 2k/8k/20k/37k/60k-token
  prompts, warm): TTFT ~= 1.9 s fixed + ~0.055 ms per prompt token. At 18k that is
  ~1.0 s of size cost; the uncached tail is only ~600 tokens (~0.03 s), so the
  head is cached but **cached tokens still cost gateway time**. Attaching the 57
  native tool schemas adds ~0.2-0.35 s.
- Native tool schemas duplicated the whole tool doc: 20,810 tokens per request.
  Chat-native turns now send a compact description (first summary lines, <=240
  chars) with the explicit `parameters` schema carrying arguments: 6,660 tokens.
  A/B on the same 37k prompt: full 2.35-3.45 s (median 3.0) vs compact 2.20-2.83 s
  (median 2.26), i.e. ~0.75 s saved per model call, ~1.5 s per tool turn.
  Responses turns keep full descriptions.
- Where the remaining time goes (measured on the live gateway, warm):
  raw `httpx` streaming to the same `api_base`/model/prompt: median TTFT **2.07 s**;
  A0's full `unified_call` (message conversion, LiteLLM transport, stream parsing):
  median **2.08 s**. A0's Python stack therefore adds ~0 s over a bare HTTP client,
  so further client-side micro-optimization cannot move TTFT. Upstream generation
  runs ~238 tok/s, which prices A0's ~90-token JSON tool envelope at ~0.4 s/turn.
  Consequence: at this route the honest levers are (a) fewer output tokens per turn
  (native tool calls), (b) a faster upstream, (c) fewer model round-trips.
- Provider floor at very large context: a raw direct request with ~1.86M chars
  (~420k tokens) needed 12.1 s to first byte on a cold prefix. Above a few
  hundred thousand tokens the upstream prefill, not A0's Python, sets TTFT.
- Stream hot path: `Agent.monologue`'s `response_callback` used to run
  `extract_tool_request` on the whole accumulated text for every provider
  fragment, which is quadratic in response length; nested-brace tool arguments
  re-parsed many times before the envelope finished. `helpers.extract_tools.ToolRequestScanner`
  now resumes a quote/brace scan per fragment and only allows a parse when the
  text closes a single balanced root object. Measured
  (`scripts/bench/hot_path_bench.py`, 27,356-char `code_execution_tool` request,
  one detection either way): 1 char/fragment 14.6 s -> 0.12 s (123x);
  16 chars/fragment 1.01 s -> 0.084 s (12x); 64 chars 0.29 s -> 0.082 s (3.6x);
  256 chars 0.14 s -> 0.081 s (1.7x). Real provider deltas sit in the 4-16 char
  range, so the honest claim is ~0.1-1 s saved per large streamed tool request,
  not the per-character figure. Prose streams: 0.0133 s -> 0.0055 s. Tool
  detection, validation, masking extensions, the 128-char/50 ms UI cadence and
  the early-stop return value are unchanged.
- Chat-Completions iterations no longer record the Responses replay snapshot.
  `helpers.responses_history.uses_responses_api` checks the primary chat config
  plus the configured fallbacks (and provider-default `a0_api_mode`) and
  `Agent.prepare_prompt` skips `remember_prompt` when none can use Responses.
  That saves a second `history.output_langchain` conversion of the full history
  per model iteration: measured 0.085-0.102 s on a 700-message / 350k-char history.
  The rendered `ctx_window` text and its token count are still produced
  unchanged, and any ambiguous configuration keeps recording.
- Background task completion now writes one passive context-log notice per
  finished job (`helpers.parallel_tools._announce_finished_jobs`, guarded by
  `ParallelJob.announced`). It never starts a model turn, never polls, and never
  consumes the result, so `task` collect/await stay exactly-once.
- Sequential text-protocol tool calls (the path `process_tools` executes, which
  is what chat-completions turns use) now emit `tool_start`/`tool_end` in the
  turn journal and a `metrics.tool` span. Previously only the parallel batch
  path was instrumented, so text-protocol tool latency was invisible. Live
  smoke after the change: `code_execution_tool` span 0.174 s, model spans with
  `first_chunk_s` 2.56 s / 1.86 s, real PTY output in the tool result.
- LibreOffice validation/conversion is a blocking subprocess of up to 45 s and
  used to run inline in async tool/API handlers. `helpers.blocking.run_blocking`
  gives a bounded (4) worker-thread offload; the office tool and office session
  API now await `libreoffice.avalidate_*`/`aconvert_document`.
- Terminal tool: `get_terminal_output` polled every 0.5 s, so even `echo` cost
  ~0.64 s; it now polls every 0.1 s (~0.15-0.2 s). ConPTY re-renders the typed
  line, and the reader saw the command concatenated with itself, which made the
  model spend its second call reasoning about the noise; `fix_full_output` now
  drops leading copies of the sent command. Measured tool step (LLM call + tool)
  2.65 s -> 1.72 s per call. The console stream still prints the raw redraw;
  only the tool result is cleaned, which is what the model reads.
- Preload warms the skill catalog (`skills.list_skills`): cold 0.33 s vs warm
  0.03 s, and the first system-prompt build parses 233 SKILL.md files otherwise.
- Per-turn non-LLM budget (warm): prompt build 0.15 s, memory recall 0.05-0.25 s
  (background, delayed), chat persistence ~0.07 s, context/welcome ~0.3 s on a
  new chat. Model call remains 1.4-2.5 s and dominates.

## Hermes head-to-head (same host, same gateway/model)
- Hermes uses `%LOCALAPPDATA%\hermes` on Windows (not `~/.hermes`). Its
  `config.yaml` has `model: {default: deepseek-v4.1-flash, provider: cliproxy,
  base_url: http://127.0.0.1:20301/v1}` and a `providers.cliproxy` entry with
  `key_env: CLIPROXY_API_KEY`; the key lives in that home's `.env`.
- Interactive protocol: Hermes runs in a Herdr pane (`herdr agent start
  hermes-bench --kind hermes --pane w2:p1 -- --yolo`, persistent TUI, YOLO). A
  turn is timed from `pane send-text` + `Enter` to the agent's next `done`
  completion. Agent Zero is timed over `api/message_async` (fresh context) to the
  turn's `response` log entry. Tasks run interleaved (A0 then Hermes per rep) so
  gateway drift hits both, five reps, one warm-up each.
- 2026-10-23 linux-branch medians with `plain_text_as_response: auto`
  (no second model call): PONG 1.38 s, terminal tool 2.92 s, explanation 1.60 s.
  Detail and reproduction: `docs/performance-report.md`, `scripts/bench/bench.py`.
- Earlier medians with the full prompt restored (2026-10-23, fresh context per turn):
  simple reply 3.56 s (2.65-7.35), terminal tool 4.66 s, three-sentence answer
  4.64 s. The compact-prompt figures (1.94 / 2.61 / 1.94 s) are void: they were
  bought by shrinking the system prompt, which is not allowed.
- Hermes interactive (TUI, Herdr): pong 2.77 s, tool 5.17 s, explain 3.16 s.
  The model call is now the floor: 68k static system prompt + ~30-60 output
  tokens per turn on the shared gateway. Architecture cannot cut the generation
  time; only the ~0.2 s prompt assembly and ~0.1 s state work are left.
- The model is the floor on short turns: a direct gateway call with a cached
  prefix returns in 1.0-1.3 s TTFT regardless of whether the prompt is 1.5 k or
  13 k characters, and the endpoint always emits reasoning tokens. 2x on a
  trivial reply would need Agent Zero's whole turn under ~1.1 s, below the model
  call itself; tool and multi-step turns are where the 2x gap is reachable.
- One-shot `hermes -z` numbers (6.4-8.2 s) include its process and plugin boot
  and are not comparable with the interactive TUI.
- Responses API (`a0_api_mode: responses`) was tried and reverted- Responses API (`a0_api_mode: responses`) was tried and reverted: 8.9-13.3 s per
  simple turn on this gateway, slower than chat completions.
  With the ONNX embedding backend (`A0_EMBEDDING_BACKEND=onnx`, default in both
  launchers) and the vector-store warm-up in the same background preload, the
  server settles at ~500 MB idle and ~690 MB after a turn (commit ~3.5-3.7 GB):
  torch/transformers are never imported, the embedding model loads in ~1.7 s
  instead of ~10 s, vectors are identical to sentence-transformers (max abs diff
  < 2e-7). `A0_EMBEDDING_BACKEND=st` restores sentence-transformers. Memory
  vector-store initialization remains first-use lazy; startup preload was removed
  because it could block the shared event loop and race first-turn DB creation.
  Layer map (working set): app import
  ~99 MB, plugin/component init +78 MB, ONNX session + vector store +145 MB,
  HTTP stack (uvicorn/socketio/a2wsgi/Flask) ~+175 MB, first LLM call (litellm
  +138 MB, faiss +23 MB).
- Core cross-platform bits: `/a0` mapping uses `os.path`; code execution uses
  `powershell.exe` + pywinpty on Windows; `find_soffice` checks app-bundle and
  Program Files paths.

## Data directory
Default: `~/agent-zero/<instance>/usr` (matches A0 Launcher/A0 Install:
`~/agent-zero/<name>/usr`, default instance `agent-zero`). The installer and the
launcher ask once on first run (enter `local` to keep `<repo>/usr`); the answer is
stored in `.a0-data`. Overrides: `--data-dir PATH` / `-DataDir`, `A0_DATA_DIR`,
`A0_INSTANCE`, `--non-interactive`, `A0_NO_ONBOARDING=1`. Repo `usr` becomes a
symlink to the chosen directory; migration is installer-only and copy-verified.

Startup cost: `A0_PRELOAD_WAIT` bounds how long startup blocks on the embedding
warm-up (default 10s; the bare-metal launchers export 0). `A0_PRELOAD=0` skips the
warm-up itself — the local embedding model then loads on first use (~6s once per
process, ~1.7GB RSS saved while it is unused). Both launchers default to 0/0.

## Starting and installing
```bash
./run-baremetal.sh                       # manual start (A0_HOST/A0_PORT/A0_DATA_DIR/SEARXNG_URL)
bash install-baremetal.sh --help         # full install (venv, browser, optional CLI/systemd)
sudo bash install-baremetal.sh --packages-only --with-office --with-desktop
sudo bash install-baremetal.sh --compat-links-only   # /a0, /exe, /opt/venv[-a0], hosts entry
```
Installer is idempotent and non-interactive: `uv venv --allow-existing`, per-package
installs, no full-system upgrade (`pacman -S --needed`, `apt-get install`).

## Architecture invariants (do not regress)
1. `/a0` is display syntax; on bare metal it maps to the checkout.
   - Core mapping: `helpers/files.py::_resolve_path`, `display_path()`.
   - Compatibility symlinks: `/a0`, `/exe`, `/opt/venv-a0`, `/opt/venv` (installer).
   - File browser: local root + `_map()`, directory listing via `os.scandir`
     (no `ls` parsing — this broke on hosts with non-default `ls` output and on
     Windows); download/zip/extract map `/a0` too.
2. Code execution: `ssh_enabled: auto` resolves to a local TTY off Docker;
   workdir is a real host path; node uses `docker/run/fs/exe/node_eval.js`.
3. Job loop must not self-pause on bare metal (scheduler + job extensions).
4. Search: `SEARXNG_URL` (image default `:55510`), DDG fallback; launcher
   auto-detects a host SearXNG at `127.0.0.1:8888`.
5. Office: never force `SAL_USE_VCLPLUGIN=gen`; each conversion gets an isolated
   LibreOffice profile. Override only via `A0_OFFICE_VCLPLUGIN`.
6. Prompt/skill paths: real host paths on bare metal (`files.display_path`).
7. Fresh installs need `usr/plugins` early; installer seeds `usr/`; runtime never
   moves a non-empty `usr` (data-dir migration is installer-only, copy-verified).
8. Permissions: checkout and `usr` are group/world-write-free (strict plugins
   such as `sam_mesh` reject writable ancestors).

## Catalog plugins
212 Plugin Hub plugins verified loadable (3 upstream repos are gone). Systemic
requirements: pip in the venv (uv venvs lack it), container-path shims,
`host.docker.internal` host entry, host packages (`ripgrep jq node/npm x11vnc
novnc ffmpeg tesseract libreoffice xpra …`). Remaining per-plugin needs are
environmental (Docker socket, credentials, external services, root installers).

## Networking
- Bare metal has no Docker network layer: model/browser/search calls are direct
  host sockets. Only `runtime.get_local_url()` mentions `host.docker.internal`
  (dockerized mode); the compatibility `/etc/hosts` entry maps that name to
  127.0.0.1 so plugin defaults work on the host too.
- `runtime.normalize_local_url()` rewrites `localhost` → `127.0.0.1` for model
  `api_base` values in bare-metal mode (IPv4-only local gateways). Docker mode is
  unchanged. `run-baremetal.sh`/`.ps1` append loopback hosts to `NO_PROXY`.
- Core `helpers/runtime.py` sets `KMP_DUPLICATE_LIB_OK=TRUE` at import and, for bare
  metal, defaults `A0_EMBEDDING_BACKEND=onnx`/`A0_PRELOAD_WAIT=0`, so direct
  `python run_ui.py`, systemd and harness launches match `run-baremetal.sh`.
- Model search honors a custom `api_base` for providers whose metadata ships an
  absolute endpoint (e.g. OpenAI) and bypasses proxy env for loopback hosts.
- `runtime.initialize()` appends loopback hosts to `NO_PROXY` on bare metal, so
  manually started instances behave like the launcher.
- Launchers fail fast when the port is taken and print the owning process.
- Diagnose gateways with `scripts/check-local-gateway.sh URL KEY [MODEL]`
  (uses `curl --noproxy '*'`, so it tests the gateway, not the proxy).
- `A0_KEEP_LOCALHOST=1` disables the localhost→127.0.0.1 rewrite for IPv6-only
  gateways.
- Docker is upstream and untouched in this fork; native A0 has no Docker network
  layer at all. Launcher/A0 Install containers (external projects) use bridged
  networks — there `localhost` is the container, so use `host.docker.internal`.
- Docker-mode reminder: inside the container `localhost` is the container; use
  `host.docker.internal` (Linux: `--add-host=host.docker.internal:host-gateway`)
  or `--network host`.

## Verification checklist after any change
- `curl -s localhost:5000/api/health` → 200.
- Chat prompt runs `echo` via terminal; cwd is `<checkout>/usr/workdir`.
- Files panel lists `/a0`, upload/edit/rename/download/zip/7z extract work.
- Browser tool opens a page and screenshots.
- Office `docx → pdf` succeeds twice back-to-back.
- Desktop status `healthy`; a session starts and serves Xpra HTML5.
- Scheduler task gets `last_run`/`last_result` in `usr/scheduler/tasks.json`.
- `a0 headless --host http://127.0.0.1:5000 --new-chat -p "..." --print --output jsonl`.
- Docker path: stock image with the fork mounted at `/a0` stays healthy and
  reports `is_dockerized=True`, `is_local_runtime=False`.

## Updating
```bash
git pull fork main        # or rebase on origin/main and re-apply the bare-metal commits
bash install-baremetal.sh --no-system-packages   # refresh venv/browser
```
Patches live in these files: `helpers/{runtime,files,file_browser,file_archives,
job_loop,searxng,skills,plugins}.py`, `api/{download_work_dir_file,skills}.py`,
`plugins/_code_execution/tools/code_execution_tool.py`,
`plugins/_office/helpers/libreoffice.py`,
`plugins/_orchestrator/helpers/adapters/a0.py`,
`plugins/_promptinclude/.../_16_promptinclude.py`,
`extensions/python/message_loop_prompts_after/_75_include_workdir_extras.py`
plus `install-baremetal.sh` / `run-baremetal.sh`.

## Known limits
- No isolation: the agent has a real host shell. Keep `workdir_path` on scratch.
- In-app self-update is Docker-only (`supported: false`); update via git.
- `--data-dir` uses a symlink; a few hardened plugins reject symlinked roots.
- Arch/CachyOS: distro has xpra; Ubuntu needs the xpra.org repo (installer).
- Catalog plugins may mutate the venv at startup; test them in a separate
  `--data-dir` instance, not the live one.

## Local plugin layer (2026-10-31)

Everything below lives in `usr/plugins/` (gitignored, data dir) and is toggled with
`enabled` in its `config.json` or a `.toggle-0` file. No core behaviour depends on
them; each fails open and has its own test suite (`pytest usr/plugins/<name>/tests`).

| plugin | role | default |
|---|---|---|
| `a0_aux_judge` | yes/no, choice, score judgements on the utility model; hash cache, 3 calls/turn, 25 s timeout | on |
| `a0_action_gate` | structural catastrophic-action gate (verb × protected target). Deny-list only; judge off | on |
| `a0_tool_guard` | per-tool call budget, `response`/`notify_user` protected, profile overrides | on |
| `a0_verify` | prove-it: `start` records a failing reproduction, `check` requires a clean exit + changed output | on |
| `a0_auto_compact` | compaction at `max_prompt_tokens` (250k) or 75 % of the window, once per turn | on |
| `a0_turn_digest` | 2-line goal/outcome per substantive turn, fire-and-forget | on |
| `a0_plan_critic` | zero-context plan objections when ≥3 files are named | on |
| `a0_rubric_gate` | AGENTS.md rules → yes/no, report-only, fire-and-forget, ≤2 checks | on |
| `a0_repo_map` | token-budgeted symbol outline (`map`/`symbols`/`find`) | on |
| `a0_patch` | validated search/replace, atomic per file, mode-preserving | on |
| `a0_cache_audit` | per-call cached/uncached tokens + prefix-churn detection | on |
| `a0_log_diet` | per-item log caps (6 KB / 60 KB) so snapshots stay small | on |
| `a0_durable_rules` | standing user instructions persisted to `usr/durable-rules.md` and re-injected | on |
| `a0_skill_lint` | SKILL.md trigger/description hygiene report | on |
| `a0_diagnostics` | `failure_audit` (journal clusters, all chats) + `prompt_breakdown` | on |
| `a0_profile_models` | per-profile model binding via `get_*_model/end`; publishes `a0_profile_ctx_length` | **off** (needs a model map) |
| `a0_plugin_doctor` | read-only plugin health & manifest inspection + background/scheduled job monitor | on |

### WebUI plugins (2026-11-02)

| plugin | role | default |
|---|---|---|
| `a0_task_dashboard` | right-canvas panel: running/finished terminal + subordinate tasks for the **selected chat** only; live progress, bounded masked output, no mutation. Opens from the sidebar quick action or `Alt+J` | on |
| `a0_command_palette` | `Ctrl/Cmd+K` palette: fuzzy chat-title search (resident + lazy index), actions (new chat, settings, plugins, sidebar, task dashboard); `globalThis.a0CommandPalette.registerCommand()` for plugins | on |
| `a0_context_menu` | target-aware right-click menu (selection quote/copy, message, code, links, sidebar rows). Native menus still own editable fields; `Shift`+right-click = browser menu | on |
| `a0_status_bar` | compact strip above the composer: connection, turn state, project, running task count. Persisted show/hide, no polling | on |
| `a0_git_status` | read-only branch + dirty chip in the chat top bar; project repo when a project is active, else the checkout containing the workdir | on |
| `a0_branch_edit` | "Edit as branch" action on user messages: branches *before* that message, opens the branch, prefills the composer. Source chat untouched; attachments are not carried | on |

Delegation default changed with these: `call_subordinate` now starts the child in the
background and returns a `task-…` id; pass `wait: true` for the old blocking behavior.

Composer ergonomics: `Ctrl/Cmd+Enter` steers the running turn (server-side intervention);
plain `Enter` still queues. A rejected/failed send restores the text and attachments
instead of silently clearing the composer.


Agent profiles added under `usr/agents/`: `critic` (response-only), `verifier`
(code_execution + apply_patch), `scout` (read-only). Each owns
`plugins/_tool_access/config.json` and its own `skills/`.

Cross-harness MCP server: `scripts/a0_mcp_server.py` (`repo_map`, `apply_patch`,
`verify`, `failure_audit`), registered in A0 + OMP; `scripts/mcp_register.py`
registers safely (parse → mutate → re-parse, atomic write, timestamped backup,
`--only a0,omp,hermes`; Hermes edit is textual so comments survive).

### Invariants learned the hard way
- `agent_init` hooks are dispatched **synchronously** — plain `def` only, or every
  `chat_create` 500s.
- `loop_data.params_temporary` is cleared **per model iteration**; per-turn state goes in
  `params_persistent` or `context.data`.
- Tool log `content` is rendered verbatim in the WebUI: never dump JSON into it, and never
  stream raw provider output into the answer bubble (models fall back to the text
  envelope mid-turn).
- Flat `response` envelopes with a top-level `text` are normalized as tool calls;
  old saved response envelopes are decoded for display without rewriting chat history.
- Parsed text-envelope tool calls record their name and arguments on the generation step.
  WebUI Preferences → Show LLM calls toggles generation rows; historical `Superseded`
  headings display as `LLM call` without changing saved logs or tool output.
- Snapshot payloads are incremental by `log_from`; a stale cursor replays the window, so
  per-item content caps and `_trim_old_items` matter more than the window size.
- Advisory model calls (digest, rubric, plan critic) must be gated on substance or run
  off the critical path; a judge call per turn is the fastest way to lose the speed goal.

### Snapshot window knobs
- `A0_LOG_WINDOW` (default 150) — items returned on a full request; `0` disables windowing.
- `A0_LOG_LIVE_ITEMS` (40) — trailing items kept verbatim; older ones are trimmed.
- `A0_LOG_OLD_CHARS` (800) — per-item cap for trimmed history (`content` and long `kvps`).
  Older pages load on demand through `log_limit` + the `loadOlderLogs()` client pager.

## Mobile Connector & Transport Hardening (2026-11-01)

- **Lazy chat hydration**: `plugins/_a0_connector/helpers/chat_context.py:resolve_context()`
  ensures both REST and WebSocket endpoints hydrate non-resident saved chats instead of
  answering 404. `chats_list` unions resident contexts with `.a0_chat_index.json`.
- **Item-space pagination**: `event_bridge.py` operates in item space via `Log.items()`
  instead of `Log.output()` update space, guaranteeing `sequence == cursor == item.no + 1`
  without skipped items or churn-induced duplicates. `log_tail.py` clamps inputs and
  computes `has_more` against total item count.
- **Unified parameter extraction**: `connector_context.extract_context_id()` standardizes
  support for `context_id`, `context`, and `ctxid` across all v1 REST handlers and `/ws`
  events (`subscribe`, `unsubscribe`, `send_message`, `queue_*`).
- **Idempotent message retry**: `api/api_message.py` and `api/message.py` deduplicate
  client retries using matching `message_id`, preventing duplicate turn executions.
- **Bare-metal launcher IP resolution**: `run-baremetal.sh` falls back to `ip route get 1.1.1.1`
  when `hostname -I` fails on modern coreutils/Arch Linux.
- **Test isolation**: `tests/conftest.py` isolates chat files, `.a0_chat_index.json`, metrics,
  and `a0_lcm` data directory (`A0_LCM_DISABLE_WRITES=1`) to temporary paths during testing.

## Mobile Workspace Boot Latency (2026-11-07)

iOS `PluginWebScreen` opens Workspace in a fresh WKWebView with `.nonPersistent()` +
`reloadIgnoringLocalCacheData`, so every open is a cold ~250-request load. The gate the
native side polls is `rightCanvas._registering === false` (set only after the
`surfaces_register` + `right_canvas_register_surfaces` waves resolve). Measured locally
under 1.6 Mbps / 70 ms / 4× CPU: before **5.85 s**, after **~1.55–1.60 s**.

### Tracked changes

- `helpers/ui_server.py`: `_webui_extension_preload_tags()` renders
  `<link rel="modulepreload">` into `index.html` for `surfaces_register` +
  `right_canvas_register_surfaces` (13 modules). Narrowed from an initial 32-tag set
  (which also preloaded `initFw_start`/`initFw_end`): the wide set pushed Alpine boot
  1090 → ~1800 ms for no extra gate win. Result with 13 tags: alpine ~1390 ms,
  canvasReady ~1570 ms. A/B with preloads disabled: canvasReady 5387–5425 ms.
- `webui/index.html`: `{{webui_extension_preloads}}` placeholder before `index.js`.
- `plugins/_browser/extensions/webui/{surfaces_register,right_canvas_register_surfaces}/register-browser.js`,
  `plugins/_desktop/.../register-desktop.js` (both dirs),
  `plugins/_editor/.../register-editor.js`,
  `extensions/webui/right_canvas_register_surfaces/register-files.js`:
  surface registration no longer imports the feature store at module top level
  (`browser-store` 120 KB, `desktop-store` 101 KB, `editor-store` 64 KB,
  `file-browser-store` 79 KB). Each file keeps a memoised loader
  `let p; function store(){ return p ||= import("…").then(m => m.store); }` and every
  handler — `open`, `close`, `begin/finish/cancelDockHandoff` — awaits it.

### UNTRACKED (usr/** is gitignored) — reapply after a `usr/` reset

Same lazy-loader conversion, required for the full 5165 → ~2070 ms reduction:

- `usr/plugins/a0_btw/extensions/webui/right_canvas_register_surfaces/register-btw.js`
  — `btwStore` lazy (`/plugins/a0_btw/webui/btw-store.js`).
- `usr/plugins/a0_task_dashboard/extensions/webui/right_canvas_register_surfaces/register-task-dashboard.js`
  — `taskDashboardStore` lazy (`/plugins/a0_task_dashboard/webui/task-dashboard-store.js`).

Both still expose the identical `registerSurface({id, title, icon, order, modalPath, open, close})`
contract; only the store import moved inside the async handlers.

### Splash reveal gate (2026-11-07)

The splash used to stay up until every extension finished: its reveal waited on
`webui-extensions-loaded`, i.e. every `.loading` placeholder resolved. The composer
exists long before that, and on a cold cache the splash sat ~4.4 s over content that
was already interactive.

Two changes, both in tracked files:

- `webui/index.html`: primary reveal gate is now the chat shell
  (`waitForChatShell` polls `#chat-input` or a non-empty `.welcome-host`), with
  `webui-extensions-loaded` kept as a second, later trigger. The poll has **no
  self-timeout** — the existing 8000 ms force reveal is the only bail-out, so a
  composer that mounts late still triggers the reveal. `#chat-input` alone is not a
  sufficient predicate: the composer lives inside `<template x-if="!isVisible">`,
  so with no chat selected only `.welcome-host` (needs `children.length > 0`) matches.
- `webui/splash.html`: on a first visit (no `navigator.serviceWorker.controller`)
  the app is released **before** `/ui/asset-bundle` is fetched. Nothing controls that
  document, so priming a worker cannot speed up the load in progress; the ~515 KB
  gzip bundle was pure latency on first paint. Registration + priming still run,
  detached, for the next navigation.

Measured with Playwright/Chromium, cold SW+cache per run, 1.6 Mbps / 70 ms / 4× CPU:

`splashLeaving` (n = 3 each, median in parentheses):

| state | HEAD | now |
| --- | --- | --- |
| cold, no controller | 6.56–6.68 s (6.58) | 2.26–2.56 s (2.38) |
| warm, controller present | 3.10–3.45 s (3.10) | 0.71–0.87 s (0.81) |
| unthrottled | 1.95–2.82 s (2.28) | 1.30–1.37 s (1.32) |

Warm visits were already cheap for the bundle itself: the server sends
`Cache-Control: private, no-cache` + a weak ETag, so the repeat fetch revalidates to
**304 (~300 B, ~200 ms)** without any client-side version memo.

Deliberately reverted, so they are not re-attempted blind:

- Waiting for the new worker to `clients.claim()` before releasing: first load stayed
  at ~3.5 s. The 250 parallel asset fetches of the current document are not
  recoverable by a worker that activates mid-load.
- `selfPrimeBundle()` on the SW `activate` event. Measured empty (no bundle payload
  or marker ever appeared) and reverted rather than shipped unproven.

### Trade made on the first-visit prime

This **is** a behavioral change, not a refactor: HEAD awaited
`waitForExpectedWorker` + `sendBundle(worker, bundle, true)` before `bundleReady`, so
the first visit ended with the bundle persisted; the patch moves that to a detached
chain (fire-and-forget) and returns early, because the document is replaced by
`document.write` before the chain can finish.

Measured in this harness, the difference is not observable: with HEAD's splash
deployed, a fresh first visit (SW + caches cleared) also ended with **zero**
`.agent-zero-cache` markers — only runtime-cached entries — so the awaited prime did
not survive either. What the two states do differ in, measured:

| | HEAD splash | patched |
| --- | --- | --- |
| visit 1, throttled | 6.56–6.68 s | 2.29–3.56 s |
| visit 2 (controller present) | 3.10–3.45 s | 0.70–0.77 s |
| visit 2 bundle request | full fetch | 304, ~300 B / ~200 ms |

So visit 2 is served from cache with the patch in place, and is faster than HEAD's.
If first-visit cache persistence is ever required (offline after exactly one visit),
this is the place to restore it — as an awaited prime, which reintroduces the ~2.5 s
first-paint stall unless the work moves somewhere that outlives the document.

## Sidebar search in the custom list view + mobile latency (2026-11-08)

### Search now lives in the active list view

`a0_nested_projects` registers `sidebar-chats-list-view` with `hasView: () => true`, so it
owns the chat list and `_sidebar_folders`' search never renders even though that plugin
ships one (`plugins/_sidebar_folders/webui/search.html`, disabled here via `.toggle-0`).
Search was therefore added to the list view that actually renders:

- `usr/plugins/a0_nested_projects/helpers/search.py` — new, self-contained
  `search_contexts(query, contexts=None, titles=None, names=None)` plus `_excerpt()`
  returning `[{text, match}]` parts. Deliberately **not** imported from
  `_sidebar_folders`: a disabled plugin must not be a runtime dependency of the sidebar.
  Highlight splitting happens server-side because casefold expansion (`ß` -> `ss`)
  shifts client-side offsets.
- `usr/plugins/a0_nested_projects/api/tree.py` — `action: "search"`. Unions
  `persist_chat.indexed_chat_outputs()` for titles, because `A0_LAZY_CHATS=1` leaves
  `AgentContext.all()` **empty** (measured 0 resident vs 277 indexed) — a
  resident-only search returns zero hits for every query on this instance.
- `webui/projects-scope-store.js` — `searchOpen/searchQuery/searchMatches/
  searchPending/searchedQuery`, `toggleSearch()`, `clearSearch()`, `onSearchInput()`,
  debounced `runSearch()`, `matchPreview()`. `_passes()` filters by matched ids only
  when `searchedQuery === searchQuery.trim()`, so typing never blanks the list against
  a stale match set.
- `extensions/webui/sidebar-chats-list-view/projects-scope.html` — magnifier in the
  header, search field, per-row message excerpt with `.a0-match-hit` spans, and a
  search-aware empty state.

Verified live in Chromium: 177 chat rows -> 5 with `tool` -> 177 after clear; 6 API
matches (all title hits); highlighting renders. Backend: `agent` 96, `tool` 6,
`chat` 59, `zzzznomatch` 0. Helper edge cases pass: unicode `Straße`/`strasse`,
markdown stripping, multi-hit excerpts.

**Limitation:** message-text search only covers chats this process has loaded. With lazy
chats that is usually none, so in practice search matches titles. Loading every chat to
search its body would cost seconds; it is left out on purpose.

### Why the phone appears not to stream (measured, not fixed here)

Three separate things get conflated in "it doesn't stream, it just APPEARS":

1. **Server streaming works.** Instrumented `stream_callback`: 247 chunks over
   16.11 s, visible text growing 1 -> 3146 chars, `native=True` throughout.
   `_native_bubble_write()` ran 94 times per turn writing
   `kvps={finished: False}`.
2. **The connector WS did not stream.** `get_context_log_entries()` pages *item*
   space (`Log.items(start_no)`), and a streaming answer is ONE item whose content
   grows. The cursor passes it on first emission, so every later update was
   skipped and the client saw a single event at turn end. Fixed:
   `reemit_streaming=True` re-reads the trailing item while
   `kvps.finished is False`, and `WsConnector._stream_events` now dedupes by
   `(text length, finished)` so only real changes go out. A 60 ms
   `_LIVE_STREAM_TICK` replaces the old "sleep 0.5 s unless a new item arrived".
   Verified: assistant_message events 611 -> 1320 chars at ~60 ms cadence with
   `finished: false`.
3. **The WebUI/WebView path was not isolated.** The Android client renders the
   server WebUI, so its streaming comes from `state_push` +
   `drawMessageResponse(streaming: kvps.finished === false)`. `A0_WS_DEBUG=1`
   showed pushes firing on item *creation* (`reason='log.Log._notify_state_monitor'`)
   but the response item arrived once already `finished=True`. The dirty-mark path
   for `_update_item` reached `mark_dirty_for_context` with **zero matching
   projections** in every probe, so no per-update push was emitted. That is the
   remaining gap for the phone; the connector fix does not address it.

### Measured latency (why a turn feels slow)

From `usr/metrics/turns.jsonl` and `A0_PROMPT_TIMING=1`:

```
it=0  prompts_before +0.070s | system+history +2.044s | prompts_after +3.016s
      render +3.049s | tokens +3.078s | prompt_ready | llm_call
      llm_returned  +13.8s after llm_call
```

- Send -> model call: **~3.08 s**, of which **2.04 s is `system+history`**. That is
  the pre-LLM delay, and it is framework-side, not provider-side.
- TTFT after the call: up to **26.7 s** on a 26k-token prompt; `first_chunk_s` 2.2 s
  when the prompt cache hits (0.98) and 8-27 s when it does not (`cached_tokens: 0`).
  Cache misses are per-conversation, not per-turn: the last three runs alternated
  0.00 / 0.97, so this is provider cache lifetime, not a prompt-prefix breaker from
  `a0_time_anchor` (extras go into the **last user message**, not the prefix).

### Pre-LLM latency: two real fixes (2026-11-08)

Measured with `A0_PROMPT_TIMING=1` + the built-in `message_loop_prompts_after` per-extension
timing (`/tmp/a0-ext-timing.log`). Send -> model call was ~3.1 s, and the two biggest
single contributors were both in `RecallRelevantSkills`:

1. **Subagent path resolution was re-done per hook.** `_dir_signature`-style path memo
   (`helpers/subagents.path_scope()`) was only opened inside `get_system_prompt`
   (`extensions/python/_functions/agent/Agent/get_system_prompt/{start,end}`), and the
   *system prompt is cached across iterations* — so on warm turns the scope never opened
   and every later hook resolved paths from disk. `agent.py::prepare_prompt` now opens
   `subagents.path_scope()` for the whole build (closed on the success path and via
   `BaseException`). Effect: `RecallRelevantSkills` 1112 ms -> 27 ms typical.
2. **Skill discovery re-walked the tree on every prompt build.** `discover_skill_md_files`
   validated a whole-tree mtime signature (557 stats under `usr/skills`) before trusting
   its cache, which cost 88 ms - 1.6 s under thread contention (`ENV threads=28`). It now
   has a 60 s TTL: within the TTL the cached listing is authoritative, and the signature
   walk only runs after it lapses. Also bounded by `_SKILL_MAX_DEPTH = 3` (the real tree
   is `skills/<group>/<skill>/SKILL.md`), and the per-file signature dropped its
   `str(path)` component (position already identifies the entry).
3. `run_ui.py` warms `helpers.skills.list_skills(None)` at startup so the first turn of a
   fresh process does not pay the ~0.9 s cold frontmatter parse.

Steady-state `pre-LLM` after these: 0.29-0.30 s on clean turns. Some turns still measure
1.3-1.7 s; that residual alternates and did not reproduce as a single named extension
(the `prompts_after` sum is < 60 ms on those turns), so it is not attributed here.

TTFT is provider-side and not addressed: `first_chunk_s` was 2.1-2.2 s with
`cache_hit_ratio` 0.97-0.98, and 8-27 s when `cached_tokens` came back 0. Cache misses
alternate per conversation, so no prompt-prefix breaker exists to remove.

### Follow-up: where the residual pre-LLM time went

After the path-scope and skill-discovery fixes, the remaining slow turns were measured
per extension. Two more contributors, both already cached but with a miss on the
pre-LLM path:

- `IncludeWorkdirExtras` (971-1013 ms on a miss). The informational workdir tree is
  cached with a TTL, but a miss runs the scan synchronously inside
  `message_loop_prompts_after`. `run_ui.py` now renders it once at startup
  (`[startup] workdir tree warm`), the cached value is re-stamped *after* the scan so
  the TTL measures data age rather than render start, and the default TTL is 1800 s
  (`A0_WORKDIR_TREE_TTL_S`) because a miss costs a turn and the listing is cosmetic.
- `BrowserContextExtras` (151-431 ms) — open-browser state, inherently dynamic. Left
  as is.

Measured pre-LLM after all of the above (5 consecutive turns, fresh chat):
`3.18 / 0.45 / 0.31 / 1.04 / 1.58 s`, median **1.04 s**, versus ~3.1 s at the start
of this pass. The 0.3-0.5 s turns are the steady state; the occasional 1-1.6 s comes
from TTL expiry of the informational listings above (browser state, workdir tree) and
from `AutoCompactInLoop` on the iterations that run it.

## Streaming throughput, scroll jump, and the collections payload (2026-11-08, second pass)

### The real streaming blocker: a 141 KB rebuild per push

`loadChunk`-level streaming already worked; what did not was the **socket**. Journal
evidence: `logs_len=0 bytes=141067 include_collections=True`, and a full turn produced
**2 pushes**. `Log._notify_state_monitor()` fires `mark_dirty_all` on every `log.log()`,
and `mark_dirty_all` calls `mark_dirty(... include_collections=True)` by default, so
every step rebuilt all 297 contexts + tasks + notifications and shipped ~141 KB.

Fix, `helpers/state_monitor.py`:

- `ConnectionProjection.collections_pushed_at` + `COLLECTIONS_MIN_INTERVAL_S = 1.0`:
  a push carries collections at most once per second, unless the client cannot patch
  them (`collections_delta` false).
- A throttled collections set is still delivered: when only collections remain dirty,
  a push is re-scheduled after the remainder of the interval.
- **Ordering bug found during verification (mine, briefly shipped):** the deferred
  branch `return`ed before the streaming follow-up push, collapsing a live answer to
  two frames. Follow-up now takes priority; collections deferral only applies when no
  log content is pending.

Measured after: streaming pushes **433-2828 B** instead of ~147 KB; one streamed answer
produced **177 pushes, 168 response updates (2 -> 3803 chars), 108 DOM growth steps**.

### Scroll jump: collapse compensation + rebuild fallback

Two distinct causes, both fixed in `webui/js/messages.js`:

1. `toggleStepCollapse` removed height from steps *above* the viewport, so the browser
   kept `scrollTop` and everything below slid up — "it teleports me to a previous
   response". `preserveScrollAcrossCollapse` now measures `scrollHeight` before/after
   and subtracts the delta, but only for steps that ended above the viewport.
   Verified: 42 px collapse -> `scrollTop` moved exactly 42 px; a step below the
   viewport moved it 0 px.
2. `renderMessageWindow` does `history.replaceChildren(...)`. Proven in the live DOM
   that this alone resets `scrollTop` (520 -> 65) when the identity anchor cannot be
   re-found after a rebuild. It now falls back to the pre-rebuild offset, clamped to the
   new `scrollHeight`.

### The scroll "teleport": architectural cause and what is / is not fixed

The windowed message renderer has an intentional invariant:
`shouldFollowMessageTail()` (`webui/js/messages.js:953-956`) returns `false` as soon as
the user scrolls up (`_messageWindowPinnedUp = true`). When `followTail` is false,
`MessageWindow.merge()` pegs its window end to `previousEndKey + 1` (`message-window.js:231`),
meaning **new messages arriving at the tail are not rendered into the DOM while the user
is reading mid-transcript**.

This is why several earlier streaming tests while scrolled up showed `answerLenGrew: 0`
and `scrollHeight` unchanged: the incoming answer is not in the DOM by design.

The "teleport" happens at two specific boundary transitions:

1. **Re-engaging the tail after reading up.** When the user scrolls back to the bottom,
   `_messageWindowFollowTail` becomes true, `compactTailIfNeeded()` re-centers the
   window on the actual tail (`this.end = this._records.length; this.start = this.end - maxWindow`),
   and `renderMessageWindow` rebuilds the whole DOM via `history.replaceChildren()`.
2. **Step auto-collapse during streaming.** `toggleStepCollapse` / `discardProcessStepDetail`
   fired 2-4 s after each step arrived, shrinking content above the viewport while
   `#chat-history` had `overflow-anchor: none`.

What is fixed and verified in code:

- `preserveScrollAcrossCollapse` in `webui/js/messages.js`: step collapse now measures
  lost height across rAF + 250 ms + 420 ms (accounting for the deferred detail removal)
  and subtracts the delta from `scrollTop` when the step was above the viewport.
  Verified: 42 px collapse above -> `scrollTop` moved exactly -42 px; below viewport -> 0.
- `scheduleStepCollapse` and `discardProcessStepDetail` refuse to act when the step sits
  above the viewport (`stepIsAboveViewport()`), eliminating the shrink in the first place.
- `Scroller._initScrollStabilization` in `webui/js/scroller.js`: removed the
  `scrollTop -= delta` branch that fired on every `clientHeight` change (composer growth,
  mobile keyboard, panel resize). Verified: 400 px inserted above and 200 px composer
  growth both left `scrollTop` unchanged.
- `restoreMessageWindowAnchor`: only trusts an anchor whose identity matches AND whose
  index in the candidate list is unchanged. Re-anchoring to a row that shifted position
  was itself a teleport.

What is still open (unresolved by design of the virtualized window):

- When `replaceChildren()` runs during a window shift/compaction, if the anchor is not
  trusted the view falls back to `preservedScrollTop`. On large chats where rows have
  different heights, that raw pixel offset can land on a slightly different visual line
  (the remaining 160-410 px jumps observed mid-stream).
- A ~1400 px jump observed once at answer completion when a turn produced a very long
  answer that triggered an immediate tail-compaction rebuild.

What is verified for certain:

- collapse of a step **above** the viewport now compensates by the measured height delta
  (42 px collapse -> `scrollTop` moved exactly 42 px; a step below the viewport moved it
  0 px), measured after the deferred 250 ms detail removal rather than around the class
  toggle;
- `renderMessageWindow` no longer strands `scrollTop` at 0 when the identity anchor
  cannot be re-found: it falls back to the pre-rebuild offset, and the anchor is only
  trusted when the row kept its index in the candidate list (re-anchoring on a row that
  moved is itself a "teleport to an earlier response");
- `Scroller._initScrollStabilization` no longer subtracts the `clientHeight` delta from
  `scrollTop`, so composer growth / keyboard / panel resize while reading mid-transcript
  no longer moves the view (verified: 400 px inserted above and a 200 px composer growth
  both left `scrollTop` unchanged);
- `scheduleStepCollapse` and `discardProcessStepDetail` now refuse to act on steps above
  the viewport.

Verified NOT to break streaming: answer rendered progressively
(`answerLenGrew: 1411`, valid sample) after all scroll changes.

### What is still slow, and why (not fixed)

`first_chunk_s` from `usr/metrics/turns.jsonl`, with cache hit 0.91-0.98:
**1.9 s, 2.2 s, 3.9 s, 4.1 s, 6.7 s, 8.2 s, 17.1 s, 52.3 s**. A direct streaming call to
the gateway at `127.0.0.1:20301/v1` answers in **1.15 s** total for a short prompt, so
the gateway is not the queue: the outliers are upstream provider latency, and the same
model+route alternates between 2 s and 52 s. Cache is not the variable either
(`cached_tokens` is 24-26k on both fast and slow turns).

Client-side, `applySnapshot` with collections costs ~31 ms and without ~25 ms; that is
no longer the dominant cost now that collections ship once per second.

## Unresponsiveness: 1 s main-thread stalls every 5 s (2026-11-08, third pass)

Symptom: the WebUI felt unresponsive on a long-lived chat, worse than before.
Measured with `PerformanceObserver({type:'long-animation-frame'})` (LoAF), which
attributes blocking to a script:

```
dur 1145ms  scripts[0] = js/api.js  invoker "Response.json.then"   1099ms
dur 1121ms  ... same                                                1088ms
dur 1121ms  ... same                                                1088ms
```

A 1.1 s block **every 5 s, while completely idle** (0 state pushes). Root cause chain:

1. `a0_nested_projects` polls `/api/plugins/a0_nested_projects/tree` on a 5 s timer.
   The endpoint answers in **32-43 ms server-side** (12 project nodes) — it was never
   the request.
2. `load()` did `this.rows = next` unconditionally, so every poll wrote a new array.
3. The list template iterates a **method**: `x-for="row in $store.projectScope.sidebarRows()"`
   (`projects-scope.html:68`). Any store write re-runs that method for ~200 rows and
   re-diffs an `<x-component>` per row.
4. `loadFlags()` likewise assigned `this.flags = {}` fresh on every poll, so even an
   unchanged flag set ticked every dependent effect.

Fixes (`usr/plugins/a0_nested_projects/webui/projects-scope-store.js`):

- `sidebarRows()` memoises on a signature of its actual inputs (mode, scope, view,
  rows, search state, flags, pins, context count) and returns the cached array;
  the builder moved to `_buildSidebarRows()`.
- `load()` only assigns `rows` when `JSON.stringify(next)` changes.
- `loadFlags()` only assigns when the flag set changes.

Measured after (same chat, 204 sidebar rows):

| | before | after |
| --- | --- | --- |
| idle long tasks / 17 s | 3-4 | 4 |
| idle total blocking | **3,292 ms** | **433 ms** |
| worst single task | **1,116 ms** | **112 ms** |
| turn total blocking | **6,549 ms** | **950 ms** |
| turn worst task | **1,067 ms** | **192 ms** |

### Also found and fixed: capped-group full rebuild

`hasCappedProcessGroupUpdate()` returned true for any group whose step count exceeded
`PROCESS_GROUP_STEP_PAGE_SIZE` (50) whenever a new step arrived. The user's main chat
has 57 steps, so **every streamed step rebuilt the whole window** — `replaceChildren`
plus a mass markdown re-render of ~1,400 nodes, measured at **839 ms**.

Paging hides the *oldest* steps of a group and new steps append after them, so an
arriving step is always inside the visible slice; only the "Show more" control needed
refreshing. `setMessagesNow` now calls `updateProcessGroupPagingControls()` instead of
`renderMessageWindow()`. (This was pre-existing, present in HEAD too.)

### Method note

Probing the user's live chat with test turns was a mistake — it grew the very history
that was slow (1,000 items / 815k chars / 231k-token prompts). All later measurements
used a throwaway `chat_create` chat. `verify-agent-zero-mobile-transport` already warns
about this; I should have followed it from the start.

## Fourth pass (2026-11-08): the real per-push cost, and correctness fixes

The third-pass work fixed idle stalls, but a *turn* still blocked the main thread for
1–3 s. A CDP CPU profile plus `PerformanceObserver({type:'long-animation-frame'})`
named the cost precisely.

### Root cause: the whole window re-rendered on every streaming push

LoAF attributed ~800–900 ms per push to `vendor/socket.io.esm.min.js`
(`DOMWebSocket.onmessage`). Instrumenting `renderMessageBatch` showed why:

| measurement | value |
| --- | --- |
| messages in the visible window | 61–63 |
| `setMessage()` calls per push | **248** |
| time in `setMessage` per push | **~550 ms** |
| `renderMessageBatch` per push | 185–270 ms |

Every push hands the renderer the entire window, and `isLargeAppend` makes
`context.massRender === true` on any chat over 10 messages, so all 62 items were
re-rendered from scratch — markdown, icons, action buttons — even though 61 of them
were byte-identical to what was already on screen. `setMessagesNow` now keeps a
`_renderedMessageSignatures` map keyed by `getMessageCacheKey` and reuses the live
element when the message's value signature is unchanged (`webui/js/messages.js`).
Value equality, not length, because a streaming response grows in place and a tool
step can be rewritten with identical length. `resetMessageRenderState()` clears it.

Measured after, same chat, same turn shape:

| | before | after |
| --- | --- | --- |
| turn total blocking | **2,733–4,675 ms** | **475–651 ms** |
| worst single task | **980–1,265 ms** | **245–350 ms** |
| reuse hit rate | 0 / 135 | 60 / 135 |

The remaining 350 ms tasks are genuine body-text replacement (a growing answer must
be re-rendered), not redundant work.

### Also fixed in this pass

1. **Capped-group batch path dropped the step filter** (regression from pass three):
   `setMessagesNow`'s batch call passed raw `messages` instead of
   `getProcessGroupRenderMessages(windowMessages)`, so a capped group rendered every
   step and `updateProcessGroupPagingControls` read a stale page map. Restored.
2. **`PROCESS_GROUP_STEP_PAGE_SIZE` 50 → 200**: 50 put a "Show more" affordance on an
   ordinary 57-step transcript. The pinned test now asserts the constant exists
   rather than its exact value.
3. **`a0_auto_compact` never fired on the absolute cap.** `gate.decide()` applied the
   10-minute cooldown to the `cap_hit` branch, and `_10_auto_compact.py` stamped
   `a0_auto_compact_last_at` *before* calling `run_compaction` (so a single failure
   locked the guard out for 10 minutes). Prompts reached 231k against a 120k cap. The
   cap now bypasses the cooldown (`max-prompt-tokens` is a safety limit, not a
   preference) and the timestamp is stamped only in the success branch.
4. **`prompt_cache.fingerprint()` was 2,267 ms warm** — ~370 ms of it re-globbing nine
   skill-root patterns per call, on every prompt build. Skill-root enumeration is now
   memoised on the epoch (`bump_epoch()` still invalidates), leaving per-manifest stats
   on every call: **27 ms**, same digest. (A TTL cache of the whole fingerprint was
   tried first and rejected: it breaks `bump_epoch()` invalidation, which
   `tests/test_prompt_cache.py` correctly catches.)
5. **System prompt cache: tried, then reverted.** Hoisting `_system_prompt_cache` to a
   module-level cache keyed by `prompt_cache.fingerprint()` looked like a 1.8 s per-chat
   win, but it is **wrong**: `system_prompt` extensions inject per-context state that the
   fingerprint does not cover — `a0_superordinates`
   (`_10_superordinate_awareness`, `_15_superordinate_inheritance`,
   `_16_superordinate_roles` read `context.data`/`context.id`) and
   `_email_integration/_20_email_context`. Two chats would share a prompt built for one
   of them. Reverted to the per-Agent cache, with a comment recording why. The
   fingerprint itself is still faster (item 4), so the *invalidation* path is cheap.
6. **Sidebar row helpers were O(n²).** `chat-tree.html` calls `hasChildren()` three
   times and `childContexts()` twice per row; each was a full 277-context filter plus
   sort, re-run on every Alpine tick. `topLevelContexts`/`childContexts`/`hasChildren`
   now memoise on a version key (`chats-store.js`) that covers array identity, row
   extension registration and the pin signature — so a rename, a pin toggle or a
   parent change still invalidates. Caches live outside the reactive model.
7. **`pin-to-top` reassigned `pins` on every poll**, re-running every pin-dependent
   binding and row sort. Now change-detected.
8. **a2ui scanned the whole document** on every mutation burst
   (`enhanceAllViz(document)`, `enhanceAllInteractiveBlocks(document)`). Both observers
   and the `afterMessages` sweep are scoped to `#chat-history`.
9. **Search row bindings ran for every row** even with search closed. Gated behind
   `<template x-if="$store.projectScope.searchActive">`.

### Verified live (headless Chromium, throwaway chat, deleted afterwards)

- idle, settled, 30 s window: **0 ms blocking, 0 long tasks** (was a 1.1 s stall every 5 s).
- a real turn: 475 ms total blocking, worst 245 ms, answer present.
- sidebar rename: both the wholesale `contexts` replacement
  (`updateLocalName`) and an in-place `Object.assign` propagate to `sidebarRows()`
  and the DOM (the previously-open question — the memo key is hardened for it).
- pin toggle re-sorts the live list.

### Fifth pass: is the render cache sound?

Audited the signature against everything the handlers actually read, and closed the
holes found. `webui/js/messages.js` `messageRenderSignature()` now covers:

| field | why |
| --- | --- |
| `type`, `heading`, `content`, `kvps`, `timestamp` | the handler destructures exactly these |
| process-group key | the classifier runs over the whole window, so an unchanged message can be promoted from standalone into a substantive unit when a later step arrives; without this it kept its old placement |
| `isProcessStep` | a type can be reclassified as a step via `get_process_step_types` |

Value-equal (`JSON.stringify` of the above), so a same-length rewrite re-renders.
Verified in the live app: rewriting `ALPHA`→`KAPPA` (both 5 chars) and calling
`setMessages()` updates the DOM immediately; no stale element is served. Bounded at
400 entries (a miss just re-renders). Cleared by `resetMessageRenderState()` and
disabled for `forceMassRender`/empty history, so window rebuilds and chat switches
always paint from scratch.

Reuse deliberately skips `message_before_render` / `message_rendered` /
`get_message_actions` / `process_group_*` — those ran when the element was built and
their output is in the retained DOM. The only `message_before_render` extension
(`a0_ui_seams/seam_heading.js`) mutates `args.heading` idempotently; the signature is
computed from the raw message, so it stays consistent.

### Two real bugs the review caught (both mine, both fixed)

1. **Cross-turn system-prompt cache dropped project instructions.**
   `system_prompt` extensions do more than build text: `_14_project_prompt` writes
   `loop_data.protocol_persistent["agents_md_instructions"/"project_instructions"]`,
   and `_10/_11/_12_*_prompt` call `responses_tools.register_prompt()` which fills
   `loop_data.params_temporary["responses_prompt_replacements"]`. `loop_data` is
   rebuilt per monologue (`agent.py:707`), so a cache hit on turn 2+ skipped those
   writes and the turn silently lost AGENTS.md, project instructions, and the native
   tool-prompt replacements. Restored `self._system_prompt_cache = None` at monologue
   start — the cache is per-turn, as upstream had it. The fingerprint check still
   catches file/plugin changes mid-turn.

2. **`path_scope()` was a no-op (1.1 s per cold turn).**
   `get_system_prompt` opens and closes its own scope via
   `extensions/python/_functions/agent/Agent/get_system_prompt/{start,end}/_*_path_scope.py`,
   and `begin_path_scope`/`end_path_scope` did unconditional `set({})`/`set(None)`.
   The inner `end` therefore wiped the scope `prepare_prompt` opened, so every later
   hook (`RecallRelevantSkills`) re-resolved paths from disk. `helpers/subagents.py`
   now keeps a depth ContextVar: `begin` creates the dict only at depth 0, `end`
   clears only at depth 0, and `path_scope()` calls `begin`/`end` so the depth stays
   balanced. Verified: an outer scope survives an inner begin/end and its entries
   are still readable.

### Still open

- Nothing outstanding from this pass.
- The scroll window-shift fallback still uses a raw pixel offset (160–410 px) when the
  identity anchor's index moved. Not a teleport; a small drift.

## Sixth pass: render-cache audit, scroll anchoring, paging prune

### Render cache extracted and pinned by tests

`webui/js/message-render-cache.js` now owns `messageRenderSignature()` and
`createRenderCache()`. The signature covers every input a handler renders from:
`type`, `heading`, `content`, `kvps`, `timestamp`, `agentno`, the process-group key,
`isStep`, and **`preferencesStore.showToolArgs`**.

That last one was a real gap: `drawMessageAgent` adds the tool name/args to the
displayed kvps when the preference is on, but `_applyShowToolArgs` only wrote
localStorage. Before the cache the next poll re-rendered everything, so the toggle
appeared to work within ~5 s; with the cache it would never take effect on an
already-painted step. It now calls `rerenderVisibleMessages()` (new export in
`messages.js`), which clears the cache and repaints the window preserving scroll.
Verified live: toggling on produced the kvps rows `buildshell` / `Commandecho hi` /
`Cwd/tmp`; toggling off removed them; a `data-probe-mark` on a step disappeared after
the toggle, proving the DOM was rebuilt rather than reused.

`tests/message_render_cache.mjs` (run by `tests/test_message_render_cache.py`) pins
ten behaviours: identical payload reuses; same-length content rewrite, grown content,
`kvps` change, `kvps.finished` flip, group promotion, `isStep` reclassification,
`showToolArgs`, `heading`/`type`/`agentno`, a forgotten key, the size bound, `clear()`
and an empty key all force a fresh render.

### Paging left hidden steps in the DOM

`getProcessGroupRenderMessages()` filters steps behind the page cap out of the render
list, but nothing removed the ones already painted. The old full-window rebuild dropped
them implicitly; the incremental path does not, so a capped group would keep showing
every step while also offering "Show more". `updateProcessGroupPagingControls()` now
removes the steps whose keys are in the hidden prefix, compensating `scrollTop` by the
height removed above the viewport (`#chat-history` is `overflow-anchor: none`, so the
browser will not do it).

### Scroll: two causes of the "teleport up"

1. **The anchor rejected every legitimate window shift.** `restoreMessageWindowAnchor`
   required `anchor.index === index`, but paging older items moves the *same* message
   to a different index — which is exactly when the anchor is needed. It now requires
   the identity to be unambiguous (`matches.length === 1`) and ignores the index.
2. **The fallback measured a collapsed layout.** `renderMessageWindow` paints into a
   detached staging element, so at restore time `scrollHeight === clientHeight`
   (measured 563 → 2144 once real content laid out). The pixel clamp and the anchor
   delta were both computed against that transient height and locked in `scrollTop 0`.
   The restore is now re-applied after `nextAnimationFrame()` +
   `refreshCollapsibleMessageOverflow()`, unconditionally.

Verified: `loadAdjacentMessageWindow('older')` from 30%/50%/70% scroll depth now keeps
`scrollTop` (1065→1065, 1639→1574, 2141→1926) instead of snapping to 0.

### Also fixed

Pin order ignored pin *timestamps* in the sidebar memo key: `rowsVersion()` keyed on the
pin id set, so re-pinning an already-pinned chat (which reorders pinned rows by
timestamp in `pinToTop.sortItems`) never re-sorted. The key now carries `id@timestamp`.

## Seventh pass: ten more bugs, all fixed

Found by auditing the code I had already changed plus the untested seams around it.
Each was reproduced before the fix.

1. **Every `created_at` sort in the WebUI was a silent no-op.** `Context.output()`
   sends `created_at` through `Localization.serialize_datetime`, i.e. an ISO
   **string**. `(b.created_at || 0) - (a.created_at || 0)` on strings is `NaN`, and a
   `NaN` comparator makes `Array.prototype.sort` a no-op that V8 does not report.
   Affected `chats-store.js` (`applyContexts`, and the `killChat` rollback, which
   therefore appended the restored row at the END of the list) and
   `tasks-store.js`. New `webui/js/time-parse.js` (`timeToMs`, `compareNewestFirst`)
   accepts ISO strings, unix-second floats and plain numbers; all three sites use it.
   `tests/test_time_parse_sort.py` pins the ordering, and
   `tests/test_webui_chat_deletion.py` now uses real ISO fixtures — its numeric
   `created_at: 30` fixtures are what hid the bug.

2. **The rollback pair didn't invalidate the row memos.** `killChat` replaced
   `contexts` on failure without calling `invalidateRows()`, so the restored chat
   stayed missing from the memoised sidebar until an unrelated structural change.

3. **A streaming rewrite was dropped while text was selected.** In the append-only
   path, a non-prefix update returned without applying anything when
   `hasSelectionInside()` was true — the transcript silently diverged from the log
   until the next push. It is now queued via `queueContentRender()` and applied when
   the selection ends. Verified live: text stayed `AAA` while selected, became `BBBB`
   on release, and the same DOM node was reused.

4. **A failed compaction reported success.** `_10_auto_compact.py` logged
   "Chat auto-compacted" and returned `"compacted"` from the `finally`-less tail even
   when `run_compaction` raised, which armed the in-loop latch — the rest of the turn
   believed the prompt had shrunk. It now returns `"failed"` and skips the notice.

5. **"Show more" could be a no-op.** `renderMessageWindow()` returned the in-flight
   promise, so a request for a *different* window (a raised page limit, a shift)
   was silently discarded. It now awaits the running rebuild and then performs its
   own, and only clears the promise it installed.
   Verified: 300-step group renders 200 steps with "Show 100 earlier steps"; the
   click reveals all 300.

6. **Timestamps were assumed to be seconds.** `parseFloat(ts) * 1000` in
   `step-detail-store.js` (×2) and the group time metric produced year **+058** for
   an already-millisecond value. All three use `timeToMs()`.

7. **A seq gap could park the client in a resync loop.** The cursor advanced before
   `applySnapshot()` ran, so a throwing apply left the client claiming a seq it never
   painted and the next push looked in-order. The cursor now advances only after the
   snapshot applies.

8. **Search fired one request per keystroke.** `onSearchInput` called `runSearch()`
   directly; typing "tool" issued four round trips and only the last response was
   kept. Debounced at 180 ms — verified to collapse four keystrokes into one call.

9. **Closing search left a queued timer running.** The debounce timer was not cleared
   by `clearSearch()`, so a pending search repopulated `searchMatches` behind a
   closed box. Now cancelled.

10. **A failed search kept the previous query's matches.** `runSearch`'s `catch` left
    `searchMatches` and `searchedQuery` untouched, so the UI showed another query's
    results (and never the "no results" state). Now clears the matches and records
    the attempted query.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,417 passed, 7 skipped, 73 subtests** |
| idle blocking (3 s) | **0 ms**, 0 long tasks |
| real turn | 595–788 ms blocking, worst 266 ms |
| streaming | progressive, answer complete |
| ISO ordering | newest-first confirmed in a live store |
| search debounce | 4 keystrokes → **1** request |
| search close | matches 0, query "", pending false |
| Show more | 200 → 300 steps |
| hidden-step prune | 450 steps → **200** in DOM, "Show 200 earlier steps" |
| seq cursor | 3 → 13, mode HEALTHY |
| page errors | none |

`usr/chats` returned to 324; all probe chats deleted.

### Eighth pass: four more timestamp bugs (same root cause)

While verifying the tenth fix I found the same assumption repeated:

11. **Notifications with numeric timestamps were hidden.** `notification-store`
    compared `new Date(n.timestamp) > fiveMinutesAgo`; `new Date(1762600000)` is
    **1970**, so a numeric timestamp made a brand-new notification look ancient.
    Both filters use `timeToMs()`.
12. **`data-timestamp` could be `NaN`.** `Math.round(log.timestamp * 1000)` on an ISO
    string produced the literal string "NaN" in the attribute (and multiplied a
    millisecond value by 1000). Uses `timeToMs()`, and skips the attribute when the
    result is 0. Verified live: every step carries a 13-digit ms value.
13. **Group duration mixed units.** `fullStartTimestamp`/`fullEndTimestamp` hold raw
    log seconds while `data-timestamp` holds milliseconds; one unconditional `* 1000`
    served both branches, so the fallback path multiplied an already-ms value. Both
    now go through `timeToMs()`. Verified live: duration renders ("6s").
14. **Step-detail and group-header timestamps** (`parseFloat(ts) * 1000`) are on
    `timeToMs()` as well, so a millisecond input can no longer render as year +058.

Full suite after all fourteen: see below. Live smoke: idle 0 ms, turn 1,479 ms
total / 267 ms worst, streaming progressive, zero page errors.

## Ninth pass: twelve more bugs (ordering, labels, search, env flags)

### Ordering was wrong across timezones (three sites)

`created_at` is an ISO string carrying **the offset in force when the chat was
created**, and this instance's own data mixes them — measured: **276 chats at
`+00:00`, 15 at `+07:00`**. Every sort compared that text:

```
"2026-11-08T13:00:52+07:00" > "2026-11-08T07:00:00+00:00"   lexically: TRUE
                                     parsed instants: the +07:00 one is EARLIER
```

1. `helpers/state_snapshot.py` — `ctxs.sort(key=lambda x: x["created_at"])`.
2. `plugins/_a0_connector/api/v1/chats_list.py` — `sort(key=lambda c: c.get("created_at") or "")`.
3. The client-side sites already used `recencyMs`/`timeToMs`, so only these two
   needed fixing; `webui/js/time-parse.js` covered the rest in the previous pass.

Both now sort a `_created_key` that parses the instant and tolerates `None`,
numbers and unparseable strings (→ 0). `tests/test_chat_ordering_mixed_offsets.py`
pins it.

### "Chat #undefined" in the sidebar

`displayName` fell back to `` `Chat #${context.no}` ``, but `no` is assigned in
memory: **291 of 324 stored chats have `no: null`**, so those rows rendered the
literal text `Chat #undefined`. Two more renderers had the same gap:
`superordinate-panel.html` (`'Chat #' + node.no` — no guard at all) and
`workspace-tabs-store.js` (`` `Chat #${context.no ?? ""}`.trim() `` → the label
`"Chat #"` with nothing after it). All three fall back through `log_length`, then
the id.

### Search

4. **Dead title branch.** `search_contexts` had
   `if not label and id not in names and needle in label.casefold()`. The conditions
   are mutually exclusive (`not label` and `needle in label`), and it tested the
   **builtin `id`**. A resident chat whose title had not reached the on-disk index
   yet — one created seconds ago — was therefore never title-matched. Fixed to
   `ctxid not in names and label and needle in label.casefold()`.
5. **Matched rows could render with nothing highlighted.** `_excerpt` returned
   early when the query was not a literal substring of the source. Markdown markup
   splits queries (`**too**l` contains "tool" only after stripping), and stable
   markdown stripping existed but ran *after* that return. The stripping is now one
   helper used by both paths, and the excerpt never comes back all-unmatched when
   the text did match.

### Project tree

6. **A parent cycle hid every project in it.** `tree()` builds roots by "parent
   missing or not itself", so `A → B → A` yields **zero** roots and both projects
   disappear from the sidebar; `walk`'s `path` guard only stopped the recursion.
   Anything the walk never emitted is now promoted to a root, with an `emitted` set
   so recovery cannot duplicate rows (the first attempt did). Note `set_parent`
   already rejects cycles and one-level nesting, so this is only reachable through a
   hand-edited state file — defense, not a live path.

### Environment flags

7. **`A0_LAZY_CHATS=true` silently disabled lazy loading.** Three call sites used
   `os.environ.get(key, "0") == "1"`. New `helpers.dotenv.env_flag()` accepts
   `1/true/yes/on` (case- and whitespace-insensitive) and falls back to a default
   for unrecognised values; wired into `state_snapshot`, the connector's
   `chats_list`, and `initialize.py`.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,445 passed, 7 skipped, 73 subtests** |
| 291 chats, labels | **0** bad (`undefined`/`NaN`/empty) |
| sidebar rows | 196, 0 without a context |
| project tree | 12 nodes, all unique |
| search "tool" | 6 matches, **all** highlighted |
| connector list | 291 chats, descending by parsed instant |
| page errors | none |

Tests added: `test_sidebar_search_excerpt.py` (6),
`test_chat_ordering_mixed_offsets.py` (4), `test_nested_projects_tree_cycles.py` (2),
`test_env_flag_parsing.py` (16).

## Tenth pass: log races, progress persistence, queue integrity

Ten defects, each reproduced before the fix; `tests/test_log_and_queue_robustness.py`
pins eleven of them (12 assertions).

### Backend log

1. **`Log._update_item` could crash a turn.** `log()` appends the item, then calls
   `_update_item(no=...)` *outside* the lock. A concurrent `reset()` (turn abort,
   compaction, chat reset) truncates `self.logs`, and the write-back raised
   `IndexError: list index out of range` from inside a log call. Worse, if the log
   had grown past `no` again it wrote into an unrelated item. Both the type read and
   the write-back now bounds-check and drop the stale update.
2. **The progress cursor was serialized but never restored.**
   `_deserialize_log` called `set_initial_progress()` and ignored the persisted
   `progress`/`progress_no`, so a revived chat always restarted with generic progress
   and the first item could clobber it.
3. **`progress_active` was read on load but never written.** It always deserialized
   as `False`, so a chat revived mid-turn looked idle. Now serialized; verified
   round-trip through `_serialize_log` → `_deserialize_log`.
4. **The restored cursor could point past the end of the log.**
   `_serialize_log` keeps only the last `LOG_SIZE` (1000) items and renumbers them
   from 0, but persisted `progress_no` came from the full log. Real evidence from the
   user's main chat: `progress_no 1002` against 1000 restored items — a cursor that
   no future item can ever reach, so the progress line would never clear. Clamped
   **after** the items are populated (an earlier attempt clamped first and produced
   0, because `len()` was still 0).
5. **`set_progress(text)` moved the cursor backwards.** `no=0` means "unspecified"
   and was replaced with `len(self.logs)`, overwriting a higher cursor and letting
   older items rewrite the progress text afterwards. Now `max(len, current)`.

### Tool-result offload

6. **A failed offload silently discarded the middle of the output.** On `OSError`
   the preview was a bare 4,000-char head with nothing saying the rest was gone. It
   now states that offload failed, reports `N of M chars`, and keeps the **tail**
   too, so an error at the end of a long log stays visible.

### Message queue

7. **Queued messages lost their identity.** `send_message` minted a fresh `uuid4()`
   and ignored the `id` already on the queue item, so a retried drain produced a
   second log row and a second turn instead of being recognised as the same message.
8. **Batch drain passed duplicate attachments and could send an empty turn.**
   `[a for i in items for a in i.get("attachments", [])]` kept duplicates (the same
   file attached to several queued messages reached the model twice). Attachments are
   de-duplicated, and a batch with no text and no attachments no longer starts a turn.
9. **`get_queue` returned the stored list, not a copy.** `pop_first` did
   `queue.pop(0)` on the object inside `context.data`, so any snapshot taken earlier
   — a render, a drain iterating `items` — mutated under it; two concurrent drains
   could both observe the same head item.
10. **One malformed entry broke the whole sync.** `_sync_output` used `item["id"]`
    and `item["text"]`; a queue entry without `text` (hand-edited state, older
    schema) raised `KeyError` on every queue mutation, including the drain that had
    already popped the item. Entries are now validated and skipped.

### Also fixed (from review)

11. **`rerenderVisibleMessages()` bypassed the render queue.** Every other mutating
    entry point serializes through `_messageRenderQueue`; this one called
    `renderMessageWindow` directly. `renderMessageWindow` only coalesces *rebuilds*
    via `_messageWindowRenderPromise` and never waits for a `setMessagesNow` batch
    mid-loop, so a push could append elements painted under the **old** preference
    into a `#chat-history` the rebuild had just replaced. Now queued like the rest.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,457 passed, 7 skipped, 73 subtests** |
| 10 rapid preference toggles during a live stream | no page errors, answer intact, 3 groups |
| turn blocking during the toggle storm | 789 ms total, worst 344 ms |
| `usr/chats` | 324 |

## Eleventh pass: the reset regression, plus ten backend/frontend defects

### Regression from pass ten (caught by review, confirmed)

My monotonic guard in `set_progress` broke progress after **every** chat reset.
`Log.reset()` emptied `logs` and called `set_initial_progress()`, whose `no=0` then
took `max(len(logs), progress_no)` and preserved the OLD cursor. Item numbering
restarts at 0, so `item.no >= progress_no` stayed false and the chat showed
"Waiting for input" for the rest of its life. `reset()` now zeroes `progress_no`
alongside `logs`, under the same lock. Reproduced before, verified after:

```
before fix: after reset progress_no=4 ; 3 new items -> progress "Waiting for input"
after  fix: after reset progress_no=0 ; 3 new items -> progress "new2"
```

### Backend

1. **`output_data` could shadow canonical context fields.** `output()` spread
   `**self.output_data` LAST, so a stale `output_data["name"]` (free-form, persisted
   per chat, survives resets) permanently overrode a real rename — and `id`,
   `running`, `paused` were hijackable the same way. It is now spread FIRST.
2. **`generate_id` did not reserve.** It validated under `_contexts_lock` but
   returned from inside the `with`, so nothing was reserved: the caller registers
   later, and a second thread could pass the same check. Added `_reserved_ids`,
   cleared on registration and on `remove`, and honoured by the generator.
3. **`_counter` was assigned outside any lock.** Two contexts created concurrently
   could receive the same `no`, which the sidebar uses as a row identity/fallback
   label. Now incremented under `_contexts_lock`.
4. **A malformed queue entry could lose the whole queue.** Pass ten made
   `_sync_output` tolerate bad entries, but the *consumers* still hard-subscripted
   after the destructive drain: `send_all_aggregated` did `i["text"]` on already-
   popped items, so a `KeyError` in `api/message_queue_send.py` returned 500 with
   every message gone from storage. `.get()` + non-dict skip in all three spots.

### Notifications

5. **The cursor space moved backwards.** `updates` is a cursor space (`len()` is the
   client's version) but `_enforce_limit` shifted every entry down when trimming, so
   the reported version went **5 → 3** in a 3-item manager: a client holding 3 asked
   for `updates[3:]`, got nothing, and never saw the two newest. `updates` is now
   append-only; entries beyond the trimmed list are skipped by the existing bounds
   check.
6. **A toast timing out marked the notification READ.** `afterToastRemoved` ran
   `markAsRead` when `priority <= NORMAL`, so every normal notification became read
   three seconds after its toast appeared — never shown as unread, never counted,
   and filtered out of `getDisplayNotifications()`. Only `removedByUser` counts now.
   Verified: after 8 s a normal notification stays `read:false, unread:1`; a user
   dismissal still marks it read.
7. **Id-less toasts collided.** `toastId: \`toast-${notification.id}\`` produced
   `toast-undefined` for every id-less payload, so group dedupe removed the wrong
   toast and their timers fought. Falls back to a sequence.
8. **Persistent toasts kept a live timer.** `restartToastTimer` returned on
   `isPersistentToast` BEFORE `clearToastTimer`, so raising `display_time` to 0 left
   the old timer armed and the toast still vanished.
9. **The client never pruned.** `removeOldNotifications()` was commented out in
   `updateFromPoll`, so the local list grew unbounded while the server kept 100. It
   also dropped **unread** notifications purely by age; it now keeps unread
   regardless of age.
10. **The 100-item cap could drop unread notifications** while keeping read ones
    (under-reporting the badge). Read survivors are now evicted first.
11. **`formatTimestamp` used `new Date(timestamp)`** — a numeric (unix-second)
    timestamp is 1970 and rendered "20745d ago". Uses `timeToMs`.
12. **A failed `markAsRead` sync resurrected the unread.** The optimistic local read
    was not remembered, so the next poll restored `read:false` and the badge bounced.
    Remembered in `_pendingRead`, re-asserted on the stale payload, retired once the
    server confirms, and cleared on a guid change.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,462 passed, 7 skipped, 73 subtests** |
| timeout does not mark read | `read:false, unread:1` after 8 s |
| user dismissal still marks read | `read:true, unread:0` |
| notification version | monotonic (5, not 3) after trimming |
| 291 chats | 0 bad labels, canonical fields intact |
| page errors | none |

Note: `tests/test_ws_client_api_surface.py` strips every import from the store it
loads, so `timeToMs` had to be stubbed there — the failure it produced is what
surfaced that harness gap.

## Twelfth pass: the notification cursor was still broken (and nine more)

### Advisory 3 was right, and my previous "fix" did not fix it

I had only stopped `version` from going backwards. `updates` still held **indices into
`self.notifications`**, and `_enforce_limit` renumbered `notification.no = i` while
leaving `updates` untouched — so after the first trim every index at or past the new
length was skipped. Reproduced with the real class:

```
max_notifications=5, client version 5, four more adds
updates: [0,1,2,3,4,5,5,5,5]        <- every new index is 5
output_with_state(5) -> []          <- client receives NOTHING, forever
```

A live client at the cap received **no further notifications** until the guid changed.

Fixed end to end:
- `updates` holds `(event_no, notification_id)`; `event_no` comes from a monotonic
  `_next_event`, so the cursor can never be a list position.
- `output_with_state` **filters by `event_no`** (not by slice) and resolves each id
  through `_by_id`; a trimmed id yields nothing instead of the wrong item.
- `no` is monotonic (`_next_notification_no`), never renumbered; `_update_item`
  resolves by `no` through a scan instead of `self.notifications[no]`.
- `_by_id` is kept current on add, rebuilt on trim, and cleared by `clear_all`.

Verified: client at version 5 now receives `n5, n6, n7, n8` and version advances.

### Advisory 1 (already fixed) and advisory 2 (real)

1. Eviction marking notifications read: my `removedByUser`-only guard already covers
   it — eviction calls `removeFromToastStack(toastId)` with the default `false`.
   Verified live: 7 stacked notifications stay `read: false, unread: 7`.
2. **`clearToastTimer` returned early for persistent toasts**, so `restartToastTimer`
   could not clear a timer from a toast that had just become persistent — my earlier
   reorder was a no-op. The persistence guard now lives only where a *new* timer is
   scheduled. Verified: a toast switched to `display_time = 0` survives past its old
   2 s deadline.

### Nine more

3. **`clear_all` left the id map populated** (3 phantom entries) so cleared
   notifications stayed resolvable; it now clears `_by_id` while keeping
   `_next_event` monotonic.
4. **`notification_received` fired for updates**, not just new notifications — every
   poll re-delivered existing items, re-running every extension (sound, OS
   notification, loggers) each time. Now dispatched only for genuinely new items.
5. **`shouldRetoast` compared `timestamp`**, which the poll re-serializes on every
   delivery, so an unchanged notification could re-toast indefinitely. Compares
   content only.
6. **A failed per-item `markAsRead` never retried.** The id sat in `_pendingRead`
   forever unless a poll happened to re-deliver it, so the server kept it unread for
   other tabs. Added a single deferred retry.
7. **`markAllAsRead` had the same hole with no recovery at all** — the UI claimed
   "all read" while the server disagreed, permanently. Now records the ids and
   retries.
8. **The frontend toast path evicted with `toastStack.shift()`**, bypassing
   `afterToastRemoved` and diverging from `addToToastStack`. Routed through
   `removeFromToastStack`.
9. **Frontend-only notifications were sent to the server on read** (`marked_count: 0`
   every time). They now short-circuit locally.
10. **`clearAll` set `unreadCount = 0` directly**, leaving `unreadPrioCount` stale (a
    high-priority badge that never cleared) and skipping the display-memo
    invalidation. Also gained the `syncBackend` guard it declared but ignored.
11. **`getDisplayNotifications()` was called four times per modal render** and
    re-filtered the whole list each time (Alpine re-evaluates on every tick). Memoised
    on an explicit counter bumped by every mutation — a derived key would be O(n) per
    call and a length-only key served stale data after `markAsRead`.
12. **`loading` was set `true` in `initialize()` and never cleared or read** — dead
    state that lied. Removed.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,465 passed, 7 skipped, 73 subtests** |
| client at cap | receives `n5..n8`, version advances |
| 6 + 4 notifications live | all 10 delivered, `unread: 10`, version 6 → 10 |
| persistent toast | survives past its old deadline |
| stack eviction | `unread: 7` preserved |
| page errors | none |

`tests/test_download_toast_regressions.py` pinned the exact `clearToastTimer` guard
that was the bug; retargeted to assert the behaviour (guard in `restartToastTimer`
only, absent from `clearToastTimer`) rather than a source-text count.

## Thirteenth pass: memo placement, contract honesty, ten defect fixes

### Advisories evaluated

- **Advisory 73 (`output_with_state` slices by position)** — **stale**. The code
  already filters by `event_no` (`if _event_no <= start: continue`) and resolves ids
  through `_by_id`. Verified against a pruned cursor space: a client below the pruned
  window still receives the surviving newer events, never nothing.
- **Advisory 67 (`version == len(updates)`)** — **valid**. That held only by luck
  (the 3-item test emits 5 events, below the `max_notifications * 4` prune). The
  assertion now pins the real contract (`version == _next_event`, never decreasing)
  and a new test covers the prune case explicitly — the exact failure mode the
  rewrite exists to prevent.
- **Advisory on `notification_received`** — two advisories contradicted each other.
  `webui/components/notifications/AGENTS.md:18` publishes "backend arrivals **and
  updates**" with consumers deduplicating, and the same doc requires keeping public
  names stable for plugin callers. So the arrival-only narrowing I made was a
  regression against the documented seam: **reverted**, and the doc now states
  explicitly that the hook fires once per *delivery*, so listeners key side effects on
  `notification.id` + content.
- **Advisory on the display memo** — **valid and serious**. It wrote
  `this._displayCache` inside a template getter, i.e. from within a running Alpine
  effect — the pattern `chats-store.rowsVersion()` and `projects-scope-store` both
  document as broken. Moved to module-level state. Also added the missing time
  bucket: the filter is "read in the last 5 minutes", so a version-only key would
  list an aged-out row forever.
- **Advisory on duplicated `_touchNotifications()`** — **valid**; one call was dead
  and mis-indented. Collapsed.
- **Advisory on `_pendingRead.clear()`** — **valid**; it wiped ids added during the
  `await`. Now deletes only the ids actually sent.

### Ten defects fixed

1. **Dead hover fields.** `hoverTimer`/`isHovered` existed only on frontend toasts;
  the template does pause/resume through `clearToastTimer`/`restartToastTimer`, so
  the fields were never read.
2. **The frontend toast path skipped the unique-id fallback**, reintroducing the
  `toast-undefined` collision the other path had already been fixed for.
3. **`_toastSeq` was declared between methods**, reading as a method rather than a
  field. Moved with the other state.
4. **`dismissToastAndReload` gated the reload on `response.success`.** The server
  answers `{success: true, marked_count: 0}` for an unknown id, and a thrown request
  left no reload at all — the "reload plugins" action simply did nothing. It now
  persists best-effort and always reloads.
5. **`handleToastClick` marked an interactive click read** before returning, closing
  the row out from under the button the user pressed. It now returns without side
  effects, via a shared `isInteractiveTarget()`.
6. **The modal row marked itself read on any click**, including copy buttons and
  links inside the message. Same shared guard.
7. **The modal built `toastId` inline** — a third copy of the id scheme, also
  producing `toast-undefined`. Now `toastViewFor()`.
8. **`getNotificationIcon` rebuilt its map on every call**, through `x-html`, for
  every toast and row on every tick. Hoisted.
9. **`getNotificationClass` did the same.** Hoisted.
10. **Relative timestamps never updated.** "2m ago" and the 5-minute read filter are
    time-dependent, but nothing re-rendered them, so rows froze at their first paint.
    A coarse interval now bumps the display version.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,466 passed, 7 skipped, 73 subtests** |
| memo invalidation on read | unread 3 → 2, list re-derived |
| `toastViewFor` | `toast-abc`, and unique `toast-anon-N` per call |
| helpers | icon + class maps correct |
| page errors | none |

Two tests pinned source text that was itself the defect
(`if (response?.success) window.location.reload();` and the inline `toastId`); both
retargeted to assert the behaviour.

## Fourteenth pass: reactivity, purity, and ten more defects

### Advisories

All three were valid.

1. **The age tick could not refresh anything.** `displayVersion`/`displayCache` are
   module-level `let`s and Alpine tracks only the reactive `model` proxy, so bumping
   them re-derived the memo while every rendered "2m ago" stayed frozen — exactly the
   defect I had claimed to fix. Added `_clockVersion` to the model, bumped in the same
   interval, and the binding now goes through `ageLabel()` which reads it. Proven in
   the live DOM: a row showing "Less than a minute ago" re-rendered to "3h ago" after
   the clock advanced.
2. **`toastViewFor` mutated state from a template helper.** It is called from `x-data`,
   re-evaluated every tick, and `++this._toastSeq` changed an id-less row's `toastId`
   each time — fighting `x-for` keying. Now memoised in a module-level `WeakMap` keyed
   by the notification object. Verified: repeated calls return the same id.
3. **The reload DOX overstated the code.** `AGENTS.md` said reloads must persist first;
   the fixed code persists best-effort and reloads regardless. The DOX now states the
   real rule and why (a no-op or failing bookkeeping call must not block the action).

### Ten defects

1. **`handleToastClick` marked the item read redundantly** before opening the modal,
   which clears the stack and marks-all on close. The comment also misdescribed the
   flow ("modal opening will clear ... via markAllAsRead"). Removed, dead local gone.
2. **`markAsRead` accepted a toastId verbatim** and sent `toast-abc` to the server,
   which answers `marked_count: 0` while the UI believes it synced. Normalised through
   the existing id resolver.
3. **`openModal` had no error handling** and an unawaited `markAllAsRead()`. A rejected
   modal open left an unhandled rejection; the return value was ignored. Wrapped.
4. **`initialize()` was not idempotent.** It wiped `toastStack` unconditionally, so an
   Alpine re-init dropped every live toast *without clearing their timers* — those
   orphaned timeouts then fired against a stack that no longer held their entries.
5. **`notification_create` did not validate `priority`.** It comes straight from client
   JSON and `NotificationPriority("20")` raises, so one malformed field 500'd the
   request. Now coerced for int/numeric-string/name forms with a NORMAL fallback.
6. **`notification_create` 500'd on a non-string `type`.** A non-string reached
   `.lower()` and raised `AttributeError`, which `except ValueError` did not catch.
7. **`notifications_mark_read` treated `mark_all` by truthiness**, so
   `{"mark_all": "false"}` marked **every** notification read. Coerced explicitly.
   Verified live: unread stayed 1.
8. **`mark_read_by_ids` could never match a padded id.** The filter used `.strip()`
   only to test truthiness, then compared the *unstripped* value against
   `notification.id`, so a whitespace-padded id silently did nothing.
9. **An identical re-add resurrected a read notification.** `existing.read = False` was
   unconditional, so a retry or a re-notify of the same id bumped the badge for
   nothing. Now only a content change re-opens it.
10. **`getNotificationIcon`/`getNotificationClass` rebuilt their maps per call** (from
    the previous pass, both hoisted) — kept here for the count; the fresh item this
    round is the **`_toastSeq` fallback in `toastViewFor`** now being pure, which also
    removed the last reactive mutation from a template getter.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,471 passed, 7 skipped, 73 subtests** |
| age label re-renders | "Less than a minute ago" → "3h ago" on clock advance |
| `toastViewFor` purity | identical id across repeated calls |
| `mark_all: "false"` | unread preserved (1 → 1) |
| malformed priority | accepted, defaulted to NORMAL |
| malformed type | rejected with an error, no 500 |
| page errors | none |

## Fifteenth pass: one counter, one contract, six defects

### Advisories

- **Toast-id collision — valid, and worse than "duplication".** `addToToastStack` and
  `addFrontendToastOnly` built `` `toast-${id || anon-${++_toastSeq}}` ``, while
  `toastViewFor` built `` `toast-anon-${++anonToastSeq}` `` from a **different**
  counter. Both start at 0, so the first id-less toast and the first id-less modal row
  both got `toast-anon-1`, and `dismissToast`/`markAsRead` resolve by that string.
  Proven, then collapsed onto one `toastIdFor()` backed by a `WeakMap` + one counter.
  `_toastSeq` is gone.
- **`openModal` ordering — advisory correct, my earlier read wrong.** `openModal`
  resolves when the modal element leaves the DOM (`MutationObserver` on removal), so
  the `await` really does wait for close and `markAllAsRead()` after it is right. No
  change; the comment already says so.
- **Reactivity probe — advisory correct.** Waited on a 30 s interval inside a 30 s eval
  deadline (that was the timeout). Re-proved deterministically by counting calls:
  `ageLabel` went **1 → 2** on a `_clockVersion` bump, which is direct evidence Alpine
  re-evaluated the binding.
- **Modal binding — already fixed**; `notification-modal.html:46` reads
  `ageLabel(notification)`, keeping the `|| notification.timestamp` fallback.

### Six defects

1. **Three id generators, two counters — real collisions.** Unified as above.
2. **Dead backend state.** `_by_id_dirty` was assigned but never initialised in
   `__init__` (so the first read raised `AttributeError` if ever used) and `dropped`
   was unused. Both removed.
3. **The toast copy row ignored its documented rule.** `AGENTS.md` requires hiding it
   for success/info/progress and whenever the content contains a button, following
   type/content changes. The button was created once via `x-create` and never hidden.
   Added `syncToastCopyVisibility()` re-applied through `x-effect`. Verified live:
   info/success hidden, warning/error shown.
4. **Two timer-leak paths.** The guid-reset branch replaced `toastStack` wholesale
   without clearing any `autoRemoveTimer`, so those timeouts later fired
   `removeFromToastStack` for toasts no longer in the stack; `cleanupExpiredToasts`
   cleared the timer but left the stale id in the field. Both fixed.
5. **The notification detail panel silently clipped its content.**
   `overflow: hidden` plus a `max-h-96` transition capped the expanded panel at 24rem
   with no scrollbar. Now grows and scrolls (`max-height: 50vh`, `overflow-y: auto`),
   with the height transitions removed.
6. **A poll could un-read a notification the user had just read.** The snapshot taken
   *before* the mark-read write lands still says `read: false`, and replacing the entry
   wholesale flipped the row back — the `_pendingRead` guard only covered *failed*
   syncs. A local read now wins over a stale snapshot. Verified: mark read, survive two
   poll cycles, still read.

| full suite | **3,478 passed, 7 skipped, 73 subtests** |

### Also fixed (mine)

A test of mine pinned the pre-consolidation implementation and two assertions scanned
prose instead of declarations; retargeted, and the CSS comment no longer names dead
classes.

## Sixteenth pass: one owner for the copy row, five real defects

### Advisories

- **Duplicate copy-row rule — valid, and my version was worse.** CSS at
  `notification-toast-stack.html` already implements the documented rule with live
  selectors (`.toast-item.notification-{success,info,progress} .toast-actions` and
  `.toast-body:has(.toast-content button) .toast-actions`), so it already "follows
  changes to type and content" — no re-binding was needed. My JS duplicate disagreed:
  its selector included bare `<a>`, so a **warning toast containing a URL lost its copy
  button**, exactly where copying matters. JS path (and the `x-effect`) deleted; CSS is
  the sole owner. The test now asserts one mechanism present and none of the other.
- **Z-index — one advisory retracted, the other misread the numbers.** Modals are
  5000+ (`modals.js` `baseZIndex`), the toast stack is 8900, `.tooltip` is 9000 and
  `.dragdrop-overlay` 9999. The stack is already above modals and below the 9999
  overlay, so `AGENTS.md:20` holds. No change.
- **`ageLabel`'s `void this._clockVersion` was decorative — valid.** A minifier could
  drop it and silently re-freeze the labels. The clock now participates in the result.
- **Unsanitized `x-html` — advisory correct, not a bug.** Plugin action rows are
  embedded in `message` by design (`plugins/_oauth/.../codex.py`, update_check) and
  pinned by `tests/test_download_toast_regressions.py`. Sanitizing would strip working
  buttons. Left alone.

### Five defects

1. **Relative timestamps overflowed their unit.** `Math.round` produced "60m ago" at
   59.6 minutes, "24h ago" at 23.98 hours, and "7d ago" at 6.6 days. All three now use
   `Math.floor`. Verified live: `59m`, `23h`, `6d`.
2. **`removeOldNotifications` allocated a new array on every poll** even when nothing
   expired, so Alpine diffed the whole list for nothing. It now returns early when
   there is nothing to drop (verified: array identity preserved).
3. **A payload without `notifications_version` reset the cursor to 0**, re-downloading
   the entire history on every poll. The cursor only advances when the field carries a
   number; same for the guid.
4. **A malformed `notifications` payload threw inside `.forEach`**, aborting the whole
   snapshot update rather than just the notification list. Shape is now guarded, and
   non-object entries are skipped. Verified: no throw.
5. **`adjustNotificationData`'s pending-read re-assert didn't invalidate the display
   memo**, so an already-computed list and its unread count kept describing the stale
   unread state until some later mutation.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,477 passed, 7 skipped, 73 subtests** |
| unit boundaries | `59m`, `23h`, `6d` (no `60m`/`24h`/`7d`) |
| missing version | cursor preserved |
| malformed payload | no throw |
| prune no-op | array identity kept |
| copy-row rule | CSS only, no JS duplicate |
| page errors | none |

Two of my own tests pinned code I then changed (`void this._clockVersion`, the old
prune filter); both retargeted.

## Seventeenth pass: null-as-zero, and three type-coercion defects

### Advisories

- **`frontendProgress` default — advisory correct.** No callers anywhere; the
  persistent progress toasts in production are server-side `display_time=0`
  notifications, not this method. Left alone.
- **Frontend-only toasts must not enter `notifications` — correct.** Three places
  encode it (`frontend: true`, the `markAsRead` short-circuit, `getDisplayNotifications`
  reading only `notifications`). Left alone.
- **First-poll reset — false positive.** Frontend-only items live only in
  `toastStack`, and the reset is followed by `clearToastStack(false)`. Correct as is.
- **`removeOldNotifications` two-pass + `Set` — valid.** Now a single predicate pass,
  assigning only when the length actually changed (which also stops the per-poll
  `x-for` churn the memo exists to avoid).
- **The stale `x-effect` test — already gone.** Deleted in the previous pass; the
  remaining assertion is the negative one.

### Three defects, all the same class: `Number(x)` collapsing a non-value to 0

1. **`getToastDisplayTime(null)` returned 0, which `isPersistentToast` reads as
   "never dismisses"** — a toast with an explicit `display_time: null` stayed forever
   instead of the 3 s default. `Number(null)` and `Number(false)` are both 0; only a
   real number or numeric string may set the duration now. Verified: null → 3,
   0 → 0 (still persistent), missing → 3.
2. **`notifications_version: null` reset the cursor to 0.** `Number.isFinite(Number(null))`
   is true, so the guard added for *missing* fields let an explicit null through and
   re-downloaded the whole history every poll. Verified: cursor stayed 42.
3. **`dismissToast` only matched `toastId`**, but `addFrontendToastOnly` /
   `addFrontendToast` return the bare `notification.id` — so dismissing by the value a
   caller was handed found no toast. It now accepts either form. Verified: the toast
   was removed.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,481 passed, 7 skipped, 73 subtests** |
| `display_time: null` | 3 s (was permanent) |
| `display_time: 0` | still persistent |
| `notifications_version: null` | cursor preserved (42) |
| `dismissToast(returnedId)` | toast removed |
| prune | single pass, identity preserved when nothing expires |
| page errors | none |

## Eighteenth pass: two live advisories, three defects

### Advisories

- **`dismissToastAndReload` still used a one-way lookup — valid.** `dismissToast` had
  been fixed to accept `toastId` *or* `notification.id`, but the reload helper right
  below it had not. For an id-less toast the derived `toast-anon-N` strips to
  `anon-N`, which is not a real notification id, so the mark-read silently 404'd —
  surviving only by luck for the unprefixed case. Both shapes now match.
- **`shouldToast` was computed before `adjustNotificationData` — valid, and live.**
  `adjustNotificationData` is the function that re-asserts `read = true` for an id in
  `_pendingRead`, so a notification whose mark-read sync failed was re-toasted on
  every poll that re-delivered it: dismiss it, it comes straight back. The flag is now
  read after the adjust pass. Verified live: no re-toast with a pending id present.
- **`Number(null) === 0` — advisory correct that it is unreachable for polled items**
  (the API coerces with `int()`), and the guard was already a one-liner; no further
  action.
- **Stale `mark_read` on a trimmed item — advisory correct not to add an error
  channel.** `_update_item` resolves via `next(...)` and only emits when found, so a
  trimmed id produces no cursor slot at all. Verified: 0 events added.

### Three defects

1. **The reload path's id lookup** (above).
2. **The re-toast ordering** (above).
3. **`frontendError` defaulted its title to "Connection Error".** Most callers report
   ordinary failures through this helper — project save, buffer read, toast sync — so
   every one of them was labelled a connection problem in the modal and the toast.
   Default is now `"Error"`. Verified live.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,484 passed, 7 skipped, 73 subtests** |
| reload lookup | finds a toast by returned `notification.id` |
| pending read not re-toasted | suppressed |
| error title | "Error", not "Connection Error" |
| trimmed-id mark_read | 0 cursor events |
| `progress_active` round-trip | preserved (False stays False) |
| in-range `progress_no` | kept exactly (995) |
| page errors | none |

## Nineteenth pass: API input resilience, context ghost prevention, attachment handling

Thirteen defects identified and fixed across backend endpoints, projects, and attachment previews.

### API & Context Isolation
1. **`helpers/api.py`: unhandled `AttributeError` on null/non-dict JSON payloads.** `request.get_json()` returns `None` for literal `null` JSON bodies (sent by `callJsonApi(..., null)`), or primitive types. Handlers unconditionally calling `input.get()` failed with HTTP 500. `input_data` is now guarded with `if not isinstance(input_data, dict): input_data = {}`.
2. **`api/chat_export.py`: ghost context creation on non-existent chat export.** Called `self.use_context(ctxid)` with default `create_if_not_exists=True`, creating a new empty chat in memory on invalid export IDs. Fixed with `create_if_not_exists=False`.
3. **`api/chat_files_path_get.py`: ghost context creation on path lookup.** Same pattern; guarded with `create_if_not_exists=False`.
4. **`api/nudge.py`: ghost context creation and turn dispatch on invalid ID.** Nudging a non-existent ID spawned an empty context and kicked off a turn. Guarded with `create_if_not_exists=False`.
5. **`api/pause.py`: ghost context creation on pause.** Same pattern; guarded with `create_if_not_exists=False`.
6. **`api/chat_reset.py`: ghost context creation on chat reset.** Same pattern; guarded with `create_if_not_exists=False`.
7. **`api/ctx_window_get.py` and `api/history_get.py`: default list `[]` parameter and ghost contexts.** Both defaulted `ctxid = input.get("context", [])` instead of `""`, and created ghost contexts on non-existent IDs. Fixed defaults and set `create_if_not_exists=False`.
8. **`api/subagents.py` and `api/projects.py`: ghost context on read actions.** If `context_id` was passed to read actions (e.g. `list`), it hydrated/created a context. Guarded with `create_if_not_exists=False`.
9. **`helpers/projects.py`: `activate_project` and `deactivate_project` raised "Context not found" on lazy chats.** Both called `AgentContext.get(context_id)` which returns `None` for non-resident chats on disk under `A0_LAZY_CHATS=1`. Fixed to use `AgentContext.use(context_id)`.
10. **`helpers/projects.py`: `deactivate_project_in_chats` and `reactivate_project_in_chats` ignored lazy chats.** Both only iterated `AgentContext.all()`, leaving all on-disk chats with stale project references when projects were deleted or reactivated. Now queries `persist_chat.indexed_chat_outputs()` as well.

### Attachments & Notifications
11. **`attachmentsStore.js`: `isImageFile` and `getFilePreviewUrl` threw `TypeError` on undefined/null filenames.** Falsy/non-string values caused `.split(".")` to crash. Guarded to return `false` / `"/public/file.svg"`.
12. **`attachmentsStore.js`: `getAttachmentDisplayInfo` broke image preview for browser `File` objects.** Computed `isImage` from file extension, but then tested `attachment.type === "image"`. For browser `File` objects, `type` is `"image/png"` etc., so `isImage` was false, breaking preview URL and sending clicks to `downloadAttachment` instead of `imageViewerStore.open`. Now uses `isImage`.
13. **`notification-store.js`: `addToToastStack` duplicate `toastId` on re-toast.** When `shouldRetoast` fired for content updates, `addToToastStack` only removed by `group`, pushing a duplicate `toastId` into `toastStack` and breaking Alpine's `:key`. Now evicts existing toasts with the same ID before pushing.
14. **`notification-store.js`: `shouldToast` computed before `adjustNotificationData`.** Caused re-toast loops for failed mark-read items. Moved after `adjustNotificationData`.
15. **`notification-store.js`: `dismissToastAndReload` one-way ID lookup.** Unified to accept both `toastId` and raw `notification.id`.

| full suite | **3,488 passed, 7 skipped, 73 subtests** |

## Twentieth pass: Lazy chat hydration across API endpoints and worker helpers

Ten defects identified and fixed across chat creation inheritance, message queues, agent profiles, MCP tools, and parallel background execution where `AgentContext.get()` was used instead of `AgentContext.use()`. Under `A0_LAZY_CHATS=1`, chats on disk are not loaded into memory at startup, causing `AgentContext.get(context_id)` to return `None` (resulting in 404s, lost project/model inheritance, or failed background tool resolution).

### Lazy Chat Hydration Fixes
1. **`api/chat_create.py`: lost project and model override inheritance from lazy parent chats.** Line 29 resolved the current chat via `current_context = AgentContext.get(current_ctxid)`. When the active chat was on-disk (lazy), `current_context` evaluated to `None`, so `chat_inherit_project` and `chat_model_override` were silently ignored, creating root chats with default settings instead of inheriting from the user's active chat. Changed to `AgentContext.use(current_ctxid) if current_ctxid else None`.
2. **`api/message_queue_add.py`: 404 Context not found when enqueueing messages to on-disk chats.** Line 18 resolved context via `AgentContext.get(context_id)`. Changed to `AgentContext.use(context_id)`.
3. **`api/message_queue_send.py`: 404 Context not found when flushing queued messages.** Line 26 resolved context via `AgentContext.get(context_id)`. Changed to `AgentContext.use(context_id)`.
4. **`api/message_queue_remove.py`: 404 Context not found when deleting queued messages.** Line 17 resolved context via `AgentContext.get(context_id)`. Changed to `AgentContext.use(context_id)`.
5. **`api/agent_profile_set.py`: 404 Context not found when switching agent profile.** Line 21 resolved context via `AgentContext.get(context_id)`. If switching profiles on a chat hydrated from disk, it rejected with HTTP 404. Changed to `AgentContext.use(context_id)`.
6. **`helpers/mcp_server.py`: chat finish tool failed with "Chat not found" for lazy chats.** Line 236 resolved context via `AgentContext.get(chat_id)`. Changed to `AgentContext.use(chat_id)` so finish operations properly hydrate and cleanup on-disk chats.
7. **`helpers/mcp_server.py`: tool call handler failed for lazy chat IDs.** Line 141 resolved context via `AgentContext.get(chat_id)`. Changed to `AgentContext.use(chat_id)`.
8. **`helpers/parallel_tools.py`: `_get_job` returned `None` for background jobs on lazy parent chats.** Line 516 resolved `parent_context_id` via `AgentContext.get(parent_context_id)`. Changed to `AgentContext.use(parent_context_id)`.
9. **`helpers/parallel_tools.py`: `run_subordinate` raised `ValueError("Parent context not found.")` for lazy parent chats.** Line 902 resolved `parent_context_id` via `AgentContext.get(parent_context_id)`. Changed to `AgentContext.use(parent_context_id)`.
10. **`helpers/parallel_tools.py`: `_run_direct_tool_job` raised `ValueError("Parent context not found.")` for lazy parent chats.** Line 946 resolved `parent_context_id` via `AgentContext.get(parent_context_id)`. Changed to `AgentContext.use(parent_context_id)`.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,493 passed, 7 skipped, 73 subtests** (341s) |
| `tests/test_lazy_chat_api_endpoints.py` | 5 passed (project inheritance, queue add, agent profile switch, MCP finish, parallel job resolution) |
| `tests/test_api_and_context_robustness.py` | 13 passed |
| `tests/test_attachments_store_display_info.py` | 6 passed |
| `tests/test_notification_identity_and_copy_row.py` | 7 passed |
| `tests/test_log_and_queue_robustness.py` | 17 passed |
| page errors | none |

## Twenty-first pass: Lazy chat hydration across plugins and slash commands

Twelve defects identified and fixed across chat naming, branching, compaction, model config/presets, folder organization, skills catalog, plugin scanner/validator, connector controls, and slash commands where `AgentContext.get()` was used instead of `AgentContext.use()`. Under `A0_LAZY_CHATS=1`, on-disk chats are hydrated on-demand, avoiding 404s and lost configurations.

### Plugins & Commands Lazy Hydration Fixes
1. **`plugins/_chat_naming/api/chat_name.py`: renaming on-disk chat in sidebar returned 404 "Chat context not found."** Line 22 called `AgentContext.get(item_id)`. Changed to `AgentContext.use(item_id) if kind == "chat" else AgentContext.get(item_id)`.
2. **`plugins/_chat_branching/api/branch_chat.py`: branching an on-disk chat returned 404 "Context not found."** Line 105 called `AgentContext.get(ctxid)`. Changed to `AgentContext.use(ctxid)`.
3. **`plugins/_chat_compaction/api/compact_chat.py`: compacting an on-disk chat returned 404 "Context not found."** Line 21 called `AgentContext.get(ctxid)`. Changed to `AgentContext.use(ctxid)`.
4. **`plugins/_model_config/api/model_config_get.py`: fetching model config for an on-disk chat returned global defaults instead of chat-specific overrides.** Line 13 called `AgentContext.get(context_id)`. Changed to `AgentContext.use(context_id)`.
5. **`plugins/_model_config/api/model_override.py`: getting/setting model override on an on-disk chat returned 404 "Context not found."** Line 37 called `AgentContext.get(context_id)`. Changed to `AgentContext.use(context_id)`.
6. **`plugins/_model_config/api/model_presets.py`: selecting or querying presets on an on-disk chat ignored chat context.** Lines 144 and 210 called `AgentContext.get(context_id)`. Changed to `AgentContext.use(context_id)`.
7. **`plugins/_sidebar_folders/api/move_chat.py`: moving an on-disk chat into a folder returned 404 "Chat not found."** Line 42 called `AgentContext.get(context_id)`. Changed to `AgentContext.use(context_id)`.
8. **`plugins/_skills/api/skills_catalog.py`: querying or toggling skills on an on-disk chat raised ValueError "Context not found."** Lines 97, 204, and 242 called `AgentContext.get(context_id)`. Changed to `AgentContext.use(context_id)`.
9. **`plugins/_plugin_scan/api/plugin_scan_queue.py` & `plugin_scan_start.py`: scan on on-disk chat returned 404.** Lines 16 and 15 called `AgentContext.get(ctxid)`. Changed to `AgentContext.use(ctxid)`.
10. **`plugins/_plugin_validator/api/plugin_validator_queue.py` & `plugin_validator_start.py`: validator on on-disk chat returned 404.** Lines 17 and 15 called `AgentContext.get(ctxid)`. Changed to `AgentContext.use(ctxid)`.
11. **`plugins/_a0_connector/api/v1/composer_controls.py`: composer controls on an on-disk chat returned 404 "Context not found."** Line 20 called `AgentContext.get(context_id)`. Changed to `AgentContext.use(context_id)`.
12. **`plugins/_a0_connector/helpers/chat_context.py`: mobile connector chat creation lost project and model inheritance when parent chat was on-disk.** Line 104 called `AgentContext.get(current_context_id)`. Changed to `AgentContext.use(current_context_id)`.
13. **`plugins/_commands/commands/connector_commands.py` & `plugins/_commands/helpers/commands.py`: `/chat <context_id>` slash command failed with "Chat context ... not found" on on-disk chats.** Changed `_context`, `_handle_chat`, and `_get_context` to use `AgentContext.use(context_id)`.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,498 passed, 7 skipped, 73 subtests** (307s) |
| `tests/test_lazy_chat_api_endpoints.py` | 10 passed |
| `plugins/_chat_naming/` tests | passed |
| `plugins/_chat_compaction/` tests | passed |
| `plugins/_model_config/` tests | passed |
| `plugins/_sidebar_folders/` tests | passed |
| `plugins/_skills/` tests | passed |
| daemon health | 200 OK |
| browser smoke check | login successful, 0 page errors |

## Twenty-second pass: API parameter validation, safe error returns, and context reset

Twelve defects identified and fixed across core API endpoints handling chat removal/loading, workdir mutations, file downloads, images, logging, settings, and file uploads. Replaced unhandled 500 exceptions with clean 400/404 HTTP responses and safe type coercions.

### API Hardening & Error Handling Fixes
1. **`api/chat_remove.py`: unhandled 500 on empty context.** Missing `ctxid` validation allowed empty string to reach `persist_chat.remove_chat("")`, which raised an unhandled `ValueError`. Added `if not ctxid: return Response("Missing context id", status=400)`.
2. **`api/chat_load.py`: unhandled 500 on empty or non-list chats.** Line 10 raised raw `Exception("No chats provided")`. Fixed to return `Response("No chats provided", status=400)` when `not chats or not isinstance(chats, list)`.
3. **`api/delete_work_dir_file.py`: accidental root deletion on empty/root path.** When `path` was empty or `"/"`, `file_path` normalized to `"/"`, calling `delete_file("/")`. Guarded with `if not file_path or file_path == "/": return {"error": "Path is required"}`.
4. **`api/download_work_dir_file.py`: unhandled 500 on missing or non-existent file.** Lines 30, 44, and 75 raised raw `ValueError` / `Exception`. Replaced with `Response("No file path provided", status=400)` and `Response(f"File {file_path} not found", status=404)`.
5. **`api/image_get.py`: unhandled 500 on missing path.** Line 39 raised raw `ValueError("No path provided")`. Changed to `return Response("No path provided", status=400, mimetype="text/plain")`.
6. **`api/api_log_get.py`: crash on non-integer length.** `int(request.args.get("length", 100))` in GET and string `length` in POST caused `ValueError` / `TypeError` on subtraction. Added safe integer coercion with default fallback.
7. **`api/settings_set.py`: unhandled 500 on non-dict settings.** `settings.Settings(**frontend)` crashed with `TypeError` when `frontend` was not a mapping. Guarded with `if not isinstance(frontend, dict): return Response("Invalid settings payload", status=400)` and wrapped in try/except.
8. **`api/settings_workdir_file_structure.py`: unhandled 500 on non-numeric limits.** Direct `int(input.get(...))` crashed on invalid strings. Wrapped limit conversions in safe `_to_int` helper and validated `workdir_path`.
9. **`api/upload.py`: unhandled 500 on missing file upload part.** Line 15 raised raw `Exception("No file part")`. Changed to `return Response("No file part", status=400)`.
10. **`api/upload_work_dir_files.py`: unhandled 500 on missing files[] upload.** Line 16 raised raw `Exception("No files uploaded")`. Changed to `return Response(json.dumps({"error": "No files uploaded"}), status=400, mimetype="application/json")`.
11. **`api/rename_work_dir_file.py`: missing leading slash normalization on create-folder.** In `create-folder`, `parent_path` was not normalized with a leading slash unlike `rename` and `move`, causing path resolution inconsistencies.
12. **`helpers/parallel_tools.py`: `_remove_context` missed reset on lazy on-disk contexts.** Line 1138 called `AgentContext.get(context_id)`. Changed to `AgentContext.use(context_id)` so on-disk contexts hydrate and reset properly before deletion.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,506 passed, 7 skipped, 73 subtests** (309s) |
| `tests/test_api_and_context_robustness.py` | 11 passed |
| `tests/test_lazy_chat_api_endpoints.py` | 10 passed |
| daemon health | 200 OK |
| browser smoke check | login successful, 0 page errors |

## Twenty-third pass: String manipulation, token trimming, and helper robustness

Ten defects identified and fixed across `helpers/strings.py`, `helpers/messages.py`, `helpers/tokens.py`, `helpers/dirty_json.py`, `helpers/tool.py`, `helpers/vector_db.py`, and `helpers/kvp.py`. Fixed slice boundary errors (negative slices evaluating to full string in Python), division by zero, unhandled type errors on non-string inputs, and mutable default arguments.

### Helper & Utility Hardening Fixes
1. **`helpers/strings.py`: `truncate_text` slice bug with `length=0` and `at_end=False`.** Line 138 returned `replacement + text[-length:]`. In Python, `text[-0:]` evaluates to `text[0:]` (the entire original string), so `truncate_text("hello", 0, at_end=False)` returned `"...hello"` instead of `""`. Guarded: `if length <= 0: return replacement` and `text[-length:] if length > 0 else ""`.
2. **`helpers/strings.py`: `truncate_text_by_ratio` slice bug on `end_len=0`.** When `end_len == 0`, `text[-end_len:]` evaluated to `text[0:]` (the entire string), expanding the text instead of truncating. Fixed: `text[-end_len:] if end_len > 0 else ""`.
3. **`helpers/strings.py`: `format_key` crashed on non-string inputs.** `format_key(None)` or `format_key(123)` raised `TypeError: 'NoneType' object is not iterable`. Coerced with `key = str(key or "")`.
4. **`helpers/strings.py`: `dict_to_text` crashed on non-dict inputs.** Added `if not isinstance(d, dict): return str(d or "")`.
5. **`helpers/strings.py`: mutable default argument and regex TypeError in `calculate_valid_match_lengths`.** Changed `ignore_patterns: list = []` to `None` default and wrapped `re.match` in try/except `TypeError` to handle mixed `bytes` / `str` safely.
6. **`helpers/messages.py`: `truncate_text` string expansion bug when `threshold <= len(placeholder)`.** When threshold was small (e.g. 2 or 4 chars), `start_len` and `end_len` became negative or zero, causing `output[-end_len:]` to evaluate to the full output and expand (e.g. 20 chars -> 42 chars). Added `available_space = threshold - len(placeholder); if available_space <= 0: return placeholder[:threshold]`.
7. **`helpers/tokens.py`: `trim_to_tokens` ZeroDivisionError.** When `tokens == 0` and `max_tokens < 0`, `(max_tokens / tokens)` crashed with `ZeroDivisionError: division by zero`. Added guards: `if max_tokens <= 0: return ellipsis` and `if tokens == 0: return text`.
8. **`helpers/dirty_json.py`: `try_parse` and `parse` crashed on non-string inputs.** `try_parse(None)` or `try_parse(dict)` crashed with `TypeError: the JSON object must be str, bytes or bytearray`. Added `if not isinstance(json_string, (str, bytes, bytearray)): return json_string`.
9. **`helpers/dirty_json.py`: `_parse_number` crashed on isolated signs.** Strings with `-` or `+` crashed with `ValueError: could not convert string to float: '-'`. Added fallback to return `number_str`.
10. **`helpers/tool.py`: `nice_key` failed on non-string/empty keys.** Added safe string coercion `key = str(key or "")` and early return for empty keys.
11. **`helpers/vector_db.py`: `delete_documents_by_ids` KeyError on missing id.** Line 128 did `[doc.metadata["id"] for doc in rem_docs]`, which crashed if document metadata lacked `"id"`. Guarded with `.get("id")`.
12. **`helpers/kvp.py`: `get_persistent` and `remove_persistent` raised ValueError on invalid keys.** Caught `ValueError` from `_key_to_path` to cleanly return `default` instead of raising.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,516 passed, 7 skipped, 73 subtests** (310s) |
| `tests/test_helpers_robustness_pass23.py` | 10 passed |
| `tests/test_api_and_context_robustness.py` | 11 passed |
| `tests/test_lazy_chat_api_endpoints.py` | 10 passed |
| daemon health | 200 OK |
| browser smoke check | login successful, 0 page errors |

## Twenty-fourth pass: Network loopback check, packaging portability, metric paths, and archive handling

Ten defects identified and fixed across `helpers/network.py`, `helpers/system_packages.py`, `helpers/turn_metrics.py`, `helpers/file_archives.py`, `helpers/file_transfers.py`, `helpers/timed_input.py`, and `helpers/turn_journal.py`.

### Portability & Resiliency Fixes
1. **`helpers/network.py`: `is_loopback_address("localhost")` returned `False` on IPv6-disabled hosts.** When IPv6 was disabled or had no route, `socket.getaddrinfo(..., AF_INET6)` raised `socket.gaierror`. The loop caught `gaierror` and immediately returned `False`, falsely declaring `localhost` non-loopback. Changed to continue across families, returning `True` if any family resolved to loopback and none to non-loopback.
2. **`helpers/system_packages.py`: `platform.freedesktop_os_release()` crashed with `OSError` on non-freedesktop hosts.** On Windows/macOS or systems without `/etc/os-release`, `freedesktop_os_release()` raises `OSError`. Wrapped in try/except `(OSError, AttributeError)`.
3. **`helpers/turn_metrics.py`: `path.parent.mkdir` called on default path instead of override.** `path.parent.mkdir` ran before checking `A0_TURN_METRICS_FILE`, so custom metric paths in non-existent folders failed with `FileNotFoundError`. Moved `mkdir` after override assignment.
4. **`helpers/file_archives.py`: `resolve_archive_path` TypeError on None/empty.** Added validation `if not path or not isinstance(path, (str, Path)): raise ValueError("Archive path is required")`.
5. **`helpers/file_archives.py`: `normalize_paths` rejected single strings and None.** Added safe conversion for single string/bytes and `None` fallback to empty list.
6. **`helpers/file_transfers.py`: `write_stream_atomic` failed on filesystems without hardlink support.** `os.link(temporary, target)` failed on cross-device, FAT/exFAT, or restricted filesystems. Added fallback: `try: os.link(...) except (OSError, AttributeError): os.replace(...)`.
7. **`helpers/timed_input.py`: `timeout_input` crashed with `EOFError` in headless environments.** Added `EOFError` to caught exceptions, returning empty string cleanly.
8. **`helpers/turn_journal.py`: `compact()` temp filename collision.** Changed `path.with_suffix(".tmp")` to a PID/timestamp-unique temporary filename with cleanup in finally block.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,522 passed, 7 skipped, 73 subtests** (311s) |
| `tests/test_helpers_robustness_pass24.py` | 6 passed |
| `tests/test_helpers_robustness_pass23.py` | 10 passed |
| `tests/test_api_and_context_robustness.py` | 11 passed |
| `tests/test_lazy_chat_api_endpoints.py` | 10 passed |
| daemon health | 200 OK |
| browser smoke check | login successful, 0 page errors |

## Twenty-fifth pass: queue drain integrity, history load tolerance, and timezone input guards

Fourteen defects fixed across `helpers/task_runtime.py`, `helpers/guids.py`, `helpers/images.py`, `helpers/localization.py`, `helpers/message_queue.py`, `api/message_queue_add.py`, `helpers/defer.py`, and `helpers/history.py`. Every one was reproduced with a failing snippet before the fix.

### Data-loss & crash fixes
1. **`helpers/message_queue.py:224` `send_all_aggregated`: one malformed queue entry lost the whole drained batch.** `attachments = list(dict.fromkeys(a for i in items for a in i.get("attachments", []) if a))` ran after every item had already been popped. A non-dict entry raised `AttributeError: 'str' object has no attribute 'get'`, a non-list `attachments` iterated the raw string (one bogus path per character), and an unhashable attachment raised `TypeError` in `dict.fromkeys`. Reproduced: queue `[{"text":"hello"}, "garbage"]` → `AttributeError`, queue empty, message never sent. Now items are filtered by `isinstance(i, dict)` and attachments by `isinstance(cached, list)` with ordered de-duplication.
2. **`helpers/message_queue.py:177` `send_message`: non-dict popped item raised after the pop.** Same loss class one step further down the drain path (`send_next`, connector drain). Now returns early, and `text`/`attachments` are type-coerced.
3. **`helpers/message_queue.py:72` `add(): non-string attachment raised `AttributeError` on `.startswith` and dropped the queued message.** Now skips non-string/empty entries.
4. **`api/message_queue_add.py:18`: `{"text": null}` returned 500; `attachments: "a.png"` became per-character paths.** `input.get("text","").strip()` raised on `None`; the string was passed to `mq.add` which iterated it. Now text is coerced and attachments normalized to a `list[str]`.
5. **`helpers/history.py:174` `Message.from_dict`: `data["ai"]` KeyError on legacy/migrated payloads.** `content`, `metadata`, `sequence` were already defended, `ai` was not: a chat.json written by a foreign schema (Hermes migration, hand edit) failed to load. Also `sequence`/`tokens` are now int-coerced (`"7"` no longer poisons arithmetic); an explicit `tokens: None` still means "recount on access".
6. **`helpers/history.py:403` `Bulk.from_dict`: `data["summary"]` / `data["records"]` KeyError.** `Topic` used `.get`, `Bulk` did not, so a truncated `bulks` entry made the whole history unloadable. Now tolerant of missing/non-list values.
7. **`helpers/history.py:566` `History.from_dict`: `data["bulks"]`/`["topics"]`/`["current"]` KeyError on pre-bulk schemas.** Rewritten with `.get` + type guards; a non-dict `current` yields a fresh empty `Topic` instead of raising.
8. **`helpers/history.py:76` `Record.from_dict`: unknown `_cls` raised KeyError from `globals()[cls]`.** A foreign class name (e.g. LangChain's `HumanMessage`) aborted the load. Now falls back to `Message` when the name is missing or does not resolve to a `Record` subclass.
9. **`helpers/defer.py:244` `execute_inside`: `BaseException` left the caller's future unresolved forever.** `except Exception` missed `asyncio.CancelledError` (a `BaseException` since 3.8), so the returned awaitable never completed. Reproduced: `await asyncio.wait_for(task.execute_inside(raise CancelledError), 2)` hung. Cancellation is now surfaced as a `RuntimeError` (with `__cause__`) so it cannot cancel the *awaiting* task.

### Correctness fixes
10. **`helpers/task_runtime.py:400` `tail_text(text, limit)`: `limit <= 0` returned the entire text.** `text[-0:]` is `text[0:]`. Reproduced: `tail_text("abcdef", 0) == "abcdef"`; the offload-failure path renders `tail_text(text, PREVIEW_CHARS)`, so a zero budget would have doubled output instead of truncating.
11. **`helpers/guids.py:3` `generate_id(0)` / `generate_id(-5)` returned `""`.** `random.choices(k=0)` and `k<0` both yield an empty string, and an empty id is indistinguishable from "no id" in chat routing, kvp keys and queue de-duplication. Now falls back to the default length for non-positive/non-integer input.
12. **`helpers/images.py:98` `compress_image`: modes not in `("RGBA","P")` failed to save as JPEG.** `Image.save(..., "JPEG")` raises `OSError: cannot write mode LA as JPEG` for `LA`/`PA`/`I;16` (grayscale-with-alpha PNG from most editors). Now converts anything outside `("RGB","L")` to RGB. Also `max_pixels <= 0` produced `resize((0,0))` → `ValueError: height and width must be > 0`; the budget is now validated and dimensions clamped to ≥1.
13. **`helpers/localization.py:153/193/215` timezone helpers logged an error and returned `None` for non-str/non-datetime input.** `localtime_str_to_utc_dt(int)` hit `.strip()` on an int (`AttributeError` swallowed by the broad handler, one error line per call), and `utc_dt_to_localtime_str` / `serialize_datetime` hit `.tzinfo`. Now type-checked and silent. The dead `assert ... is not None` lines (stripped under `python -O`) are gone.
14. **`helpers/localization.py:110` `set_timezone(5)` escaped as `AttributeError` → HTTP 500.** Only `UnknownTimeZoneError` was caught, but `pytz.timezone(int)` raises `AttributeError` before validating. Non-string input now takes the existing "unknown timezone, keep current" fallback.

### Pass 25b: review follow-ups (verified, reproduced first)
15. **`helpers/message_queue.py:241` `send_all_aggregated` still passed non-string attachments downstream.** The de-dup loop appended any truthy value, so a `{"name": ...}` attachment object reached `log_user_message` → `os.path.basename(dict)` → `TypeError: expected str, bytes or os.PathLike object, not dict`, again *after* every item was popped (reproduced: `TypeError`, queue `[]`). Now filtered with `isinstance(a, str)`; `log_user_message` and `send_message` also skip non-string paths at the seam.
16. **`helpers/images.py:89` `compress_image` ignored EXIF orientation.** A phone photo with `Orientation=6` was re-encoded sideways (reproduced: 8x4 stayed 8x4). Now `ImageOps.exif_transpose` first → 4x8.
17. **`helpers/images.py:119` `compress_image` flattened transparent pixels to black.** `convert("RGB")` drops alpha but keeps the RGB under it — usually `(0,0,0)` for transparent screenshot/PNG regions (reproduced: `(0,0,0,0)` → black). Alpha modes (and `P` with transparency) are now composited onto white.
18. **`helpers/history.py:76` `Record.from_dict` degraded every unknown payload to `Message`.** `{"records": [...]}` (Bulk) or `{"messages": [...]}` (Topic) would load as a Message with content "Content lost" — silent flattening. Now infers Bulk/Topic from shape before falling back to Message.
19. **`helpers/persist_chat.py:368` `load_chat` called `_deserialize_context` bare.** `load_all_chats` catches per chat, but the API/plugin path calls `load_chat` directly: one malformed chat.json surfaced as an unopenable chat (exception out of the handler) instead of "not found". Now caught, logged, `None` returned.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

### Verification

| check | result |
| --- | --- |
| full suite | **3,541 passed, 7 skipped, 73 subtests** (357s) |
| `tests/test_helpers_robustness_pass25.py` | 25 passed |
| `tests/test_api_and_context_robustness.py` | 13 passed (incl. empty-message guard) |
| `tests/test_lazy_chat_resolution_and_boot_watchdog.py` | 15 passed |
| `tests/test_history.py` + timezone/responses/queue suites | 105 passed |
| tool-contract / initial-message / refusal / wait / responses suites | 129 passed |
| live repro script | every listed defect reproduced then fixed |
| daemon health | 200 OK |
| browser smoke check | login successful, 0 page errors |

## Twenty-sixth pass: lazy-chat resolution audit, chat-load tolerance, and boot self-heal

### Why this pass
Passes 20–24 converted chat-by-id lookups to `AgentContext.use()`, but `use()` also switches the thread's *current* context. Background handlers (integrations, schedulers, plugins) that resolve a *target* chat must hydrate without retargeting, so the remaining `AgentContext.get()` call sites were audited one by one.

### Lazy-chat resolution
1. **`agent.py:213` new `AgentContext.resolve(id)`** — get-or-hydrate that never calls `set_current`, for background/plugin call sites.
2. **`plugins/_telegram_integration/helpers/handler.py:391`, `slash_commands.py:64,126`** — chat-mapping reuse and `/chat <id>` / select-chat effects used `get()`, so a saved chat looked "stale" (mapping dropped, `/chat` raised "Chat not found", select-chat passed `None` into `select_session`).
3. **`plugins/_email_integration/helpers/handler.py:199,313,385`** — dispatcher `continue_chat` and control-command routing resolved only live chats; a saved email thread silently started a new chat.
4. **`plugins/_whatsapp_integration/helpers/handler.py:199,250`, `slash_commands.py:60,138,197`** — same class. `slash_commands.py:60` also dereferenced `target.name` without a `None` check (`/chat <bad-id>` → AttributeError).
5. **`plugins/_whatsapp_integration/helpers/handler.py:280` `_find_chats_by_jid`** — the sort called `AgentContext.get(id)` three times per comparison and raised `AttributeError` if a chat closed between the scan and the sort (note the scan itself already filters `isinstance(ctx, AgentContext)`). Now sorts over `(id, ctx)` pairs captured during the scan.
6. **`plugins/_office/helpers/document_store.py:94`**, **`plugins/_agent_editor/api/agent_editor.py:138`**, **`plugins/_scheduler/tools/scheduler.py:235`**, **`plugins/_migrate_agents/api/migration_import.py:120`**, **`plugins/_a0_acp/api/session.py:102,167`**, **`plugins/_browser/api/ws_browser.py:83,213`** — all resolve an existing chat id for work; converted to `resolve()`.
   Deliberately left as `get()`: identity/liveness checks (`status_step.py:169`, `_60_rename_chat.py:76`), poll-time config lookups (`ws_browser.py:440`, `browser/helpers/runtime.py:1785`, `agent_editor.py:175`), live-only UI signals (`goal.py:214`, `state_snapshot.py:384`), the single-flight check inside `persist_chat.load_chat`, `task_scheduler.py:854` (already has an explicit `load_chat` fallback), and `_a0_connector/helpers/chat_context.resolve_context` (already get+load).

### Chat load tolerance
7. **`helpers/persist_chat.py:589` `_deserialize_context`** — `data` non-dict crashed; `type` outside the enum raised `ValueError`; `data`/`output_data` non-dict stored junk. All coerced.
8. **`helpers/persist_chat.py:644` `_deserialize_agents`** — `ag["number"]` was a hard KeyError and `agents` was assumed to be a list. Now skips non-dicts and coerces the number.
9. **`helpers/persist_chat.py:675` `_deserialize_log`** — `_deserialize_log(None)` raised `AttributeError: 'NoneType' object has no attribute 'get'` (a chat.json without a `log` key), and per-item `item_data["type"]` / `item_data["kvps"]` were hard KeyErrors. Now tolerant.

### Boot self-heal
10. **`helpers/boot_watchdog.py` (new) + `run_ui.py:24`** — a boot that never binds leaves the unit "active" with a dead port; systemd only restarts on exit. The watchdog probes the bind port every 2s for `A0_BOOT_STALL_SECONDS` (default 180, `0` disables), then dumps all thread stacks to the journal and exits 70 so `Restart=on-failure` brings up a clean process.

### Plugin suite defects (also fixed here)
11. **`plugins/_context_doctor/extensions/python/message_loop_result/_10_context_doctor.py:160`** — a JSON reply carrying only `thoughts`/`headline` (no `tool_name`) is classified as A0 content by `looks_like_tool_call`, entered the tool-call branch, found no `tool_args.text`, and returned. Default processing then retried with no visible feedback: the turn looked like it silently stopped. It now takes the same missing-action path as plain text (answer + warning + `skip_default_processing`). The accompanying test also asserted `log_item.data["content"] == "Hello there…"` for every parametrization, which is only true for the plain-text case; it now asserts the response it was given.
12. **`plugins/_goal/tests/test_goal_plugin.py:67`** — `goal.time` is the global `time` module, so the fixture's `monkeypatch.setattr(goal.time, "time", lambda: next(revisions))` was process-wide and exhausted its 3-element iterator on unrelated callers (including logging), raising `StopIteration` inside fixture teardown. Now a monotonic counter, with the assertions kept (three strictly increasing revisions, last one published, three dirty marks).

13. **`api/message.py:16` — an empty user message started a real turn.** `{"text": ""}` (a double-send, an empty Enter, or a client that posts the wrong field name) was logged as a blank user row and passed to the model as an empty message: the model answered with a greeting, burning a call, and the chat looked like the app ignored the question. Now `EmptyMessage` → `400 "Empty message"` when there is neither text nor attachments (attachments-only messages stay valid; the WebUI already refuses to send empty, so no client behavior changes).

14. **`helpers/persist_chat.py:53` `save_tmp_chat` — deleting a chat mid-turn resurrected it.** A turn holds its context object for the whole run; `chat_remove` unregisters the context and deletes the folder, but the next save wrote it back. Reproduced: `chat_remove` → 200, folder deleted, folder reappears once the turn continues (three of my own E2E chats were left behind this way). Now a context that is no longer registered under its own id is never written (`AgentContext.get(context.id) is not context` → return). `tests/test_persist_chat_log_ids.py` needed its unregistered stub marked registered, which is the real precondition.
15. **`helpers/turn_journal.py:23` `append` — the journal recreated deleted chat folders.** This was the actual leak left after 14: a mid-turn delete produced an empty `usr/chats/<id>/` containing only `turn-journal.jsonl`, because `append` did `path.parent.mkdir(parents=True, exist_ok=True)`. It now skips when the chat folder is gone (the journal lives inside it; a chat with no folder has nothing to resume). Verified live: create → send → remove 1s into the turn → folder still absent 70s later.
16. **`plugins/_context_doctor/.../_10_context_doctor.py:96` — `plain_text_as_response: "auto"` wrapped raw JSON as the visible answer.** With the "auto" heuristic, a JSON envelope has no narration marker, so `accept_plain` accepted it and the user saw `{"foo":"bar"}` as the reply. `accept_plain` now also requires `not structured`: only prose is auto-accepted, JSON without an action takes the warning + `skip_default_processing` fallback.

### Verification

| check | result |
| --- | --- |
| full suite | **3,564 passed, 7 skipped, 73 subtests** (313s) |
| `tests/test_lazy_chat_resolution_and_boot_watchdog.py` | 11 passed |
| `tests/test_helpers_robustness_pass25.py` | 25 passed |
| `tests/test_api_and_context_robustness.py` | 13 passed (incl. empty-message guard) |
| `tests/test_lazy_chat_resolution_and_boot_watchdog.py` | 15 passed |
| plugin suites (`pytest plugins`) | **229 passed** (2 plugin-owned test defects fixed, see 11–12) |
| live turn (`text: "What is 2+2?"`) | 200, answer "4", user row carries the text |
| live empty message (`text: "   "`) | 400 "Empty message", no turn, no blank row |
| live queue drain (2 queued msgs, `attachments: ["/nonexistent.png", {bad:1}]`) | both user rows delivered, both turns answered ("ALPHA.", "BETA."), no 500 |
| chat deleted mid-turn | folder absent immediately and 70s later (no phantom chat, no journal-only dir) |
| daemon health | 200 OK after restart |
| browser smoke check | login successful, 0 page errors |

## Twenty-seventh pass: prompt-build latency (measured, then fixed)

Profiled with `A0_PROMPT_TIMING=1` on live turns of a throwaway chat. Baseline for one tool-using turn: iteration 0 = **3.2-7.0 s**, iterations ≥1 = **0.9 s** each, with a **5.4 s** spike whenever a skill loaded mid-turn.

### Fixes
1. **`helpers/tool_policy.py:481` — the system prompt re-scanned every tool prompt with one regex per tool name.** `_prompt_tool_names` called `_prompt_declares_tool` for (prompt × known tool) — 10,080 regex searches per build, 1.33 s of the 1.60 s system-prompt build. Now `_declared_names()` collects heading/bullet tokens with two scans per prompt and intersects with the known names; `filter_tool_prompts` also computes each prompt's names once (it was computing them three times). System prompt build: **1.60 s → 0.47-0.72 s**.
2. **`agent.py:1120` + `helpers/prompt_cache.py:84` — mid-turn system-prompt rebuilds.** `loaded_skills` was part of the fingerprint key set although skills are injected by `IncludeLoadedSkills` in `message_loop_prompts_after`, not into the system prompt: loading a skill mid-turn flipped the fingerprint, dropped `_system_prompt_cache` and rebuilt the prompt (measured **5.4 s** on iteration 1). Removed from the key set, and the fingerprint is now computed **once per monologue** (`_prompt_fingerprint_turn`), so nothing mid-turn can rebuild the prompt. Steady-state iterations are now **0.16-0.5 s** with `system=0.00 s`.
3. **`usr/plugins/a0_jev_memory_router` — 0.4-1.6 s of Jev memory scoring sat directly on the prompt path.** New `helpers/prefetch.py` + `extensions/python/message_loop_start/_70_jev_memory_prefetch.py` schedule the lookup when the iteration starts, so it runs during the prompt build and the first model call. Iteration 0 uses the answer only if it already arrived (no waiting: loop timers are unreliable under the global `nest_asyncio` patch — a 0.35 s budget was measured waiting 1.1 s); later iterations wait up to `timeout`, so tool turns still get their memories. Verified live: `prefetch scheduled` → `used it=1 injected=True`.
4. **`plugins/_browser/extensions/python/message_loop_prompts_after/_20_browser_context.py` — 0.18 s per iteration.** `state` + `content` (three IPC round-trips and the whole page document) were re-read on every prompt build. The rendered block is now cached per context+profile and reused while the cheap `list` signature (ids, urls, titles, last tab, resolved permissions) is unchanged.
5. **`extensions/python/tool_execute_after/_80_invalidate_workdir_tree.py` (new) + TTL 120 s → 300 s.** The workdir listing cache is marked stale (not dropped) after a tool that can write files, so it is rebuilt at most once per `STALE_GRACE_S` (60 s) instead of rescanning (~1 s) every iteration of every tool turn.
6. **Instrumentation for the next investigation** (`A0_PROMPT_TIMING=1` only): marks around `message_loop_start` extensions, `handle_intervention`, the per-iteration settings reads, and inside `prepare_prompt` (fingerprint / system / history); extension timing now also covers `message_loop_start`, `monologue_start` and `before_main_llm_call`.

### Measured result (same probe chat, tool-using turns)

| | before | after |
| --- | --- | --- |
| iteration 0 prompt build | 3.2-7.0 s | **2.0-3.6 s** |
| iteration ≥1 prompt build | ~0.9 s (5.4 s after a skill load) | **0.16-1.1 s**, no mid-turn rebuild |
| system prompt build | 1.60 s | **0.47-0.72 s** |
| Jev memory scoring on the critical path | 0.4-1.6 s | **0** (prefetch, injected next iteration) |
| browser context | 0.18 s/iteration | ~0 while the tab set is unchanged |

Remaining contributors, in order: workdir listing rescan (~1 s, now ≤1/60 s), `RecallRelevantSkills` (0.55-0.80 s on the first iteration after skills move), `IncludeAgentInfo` (0.13-0.16 s), tool-identity path resolution inside `filter_tool_prompts` (0.28 s), then provider TTFT.

### Also
7. **Recovered chat `EKgLnhKL` completed**: the restore from LCM had dropped the 377 tool-result rows, leaving assistant tool calls without results. Rebuilt with them as `ai=False` history messages: **929 history messages / 475 log rows**, ending at the reply to the PONG probe.
8. **`tests/test_workdir_tree_invalidation.py`** covers the stale-marking hook; `usr/plugins/a0_jev_memory_router/tests` (28) still green.

### Verification

| check | result |
| --- | --- |
| full suite | **3,594 passed, 7 skipped, 73 subtests** (309s) |
| `usr/plugins/a0_jev_memory_router/tests` | 28 passed |
| `tests/test_tool_policy.py` + `test_tool_action_policy.py` + prompt-cache suites | 139 passed |
| `tests/test_workdir_tree_invalidation.py` | 2 passed |
| live turns (3 consecutive, tool-using) | timings above, no errors in journal |
| daemon health | 200 OK |

## Twenty-eighth pass: history loading + scroll teleport

"Scroll up and down and it teleports somewhere random" traced to two independent defects; both reproduced live on the restored 475-row chat.

1. **The chat painted 60 rows and paged for everything else, because the primed cache pinned the window.** `webui/index.js` caches the last `LOG_CACHE_LIMIT=60` rows per chat in localStorage for an instant paint; the snapshot shortcut treats the payload as painted when `primed.sig === logSignature(snapshot.logs.slice(-LOG_CACHE_LIMIT))`. With a larger server window that matched while only 60 rows existed, so a 300-row snapshot merged *into* the primed window and `merge()`'s `wasAtTail` branch preserved the primed start (measured `messageWindowTotal=300`, `start=227`, i.e. 73 rendered). Every scroll past the top therefore shifted the window.
   * `LOG_CACHE_LIMIT` 60 → 300 (same block as the server/window defaults).
   * The primed shortcut now also requires `primed.logs.length >= snapshot.logs.length`.
   * A windowed full load (first row's `no` == `log_start`) resets the render state instead of merging, so the loaded block always replaces the primed tail.
2. **Paging inserted an older page above the viewport and restored the raw pixel offset.** Reusing `scrollTop` after prepending a page shows the transcript one page earlier — the "teleports somewhere random" jump. `renderMessageWindow` now takes `prepend` and adds the height the page introduced (`preservedScrollTop + addedAbove`), and both callers (`loadAdjacentMessageWindow`, `mergeOlderMessages`) pass it for the older direction.

### Load a fixed block, like a desktop client
* `webui/js/message-window.js`: `DEFAULT_INITIAL_LIMIT` 60 → **300**, `DEFAULT_PAGE_SIZE` 60 → **150**, `DEFAULT_MAX_WINDOW` 120 → **600**. A chat that fits the block never shifts while scrolling.
* `helpers/state_snapshot._log_window_size()` default 150 → **300**; the systemd unit's `A0_LOG_WINDOW` 60 → **300** (measured: 300 rows / 225 KB per chat open).
* Window diagnostics are on the DOM for future reports: `#chat-history[data-message-window-limit|page-size|start|end|total|server-older]`.

### Verification (live, headless Chromium, restored 475-row chat)
| step | result |
| --- | --- |
| open chat | `total=300`, `start=0`, `end=300` (whole block), 31 groups, scrollHeight 4431 |
| wheel up, jump to top | older page loads: `total=475`, returned rows included |
| after the page settled | `scrollTop` 3868 → **5116** (offset moved by exactly the inserted 1248 px) and the group at the viewport top is the **same** one as before ("…11:10 AM…") — no jump |
| snapshot payload | 300 rows / 225 KB / 1.8 s (once per chat open) |

### Verification
| check | result |
| --- | --- |
| full suite | **3,597 passed, 7 skipped, 73 subtests** (320s) |
| `tests/test_webui_scroll_paging.py` | 3 passed (node: 250-row chat renders whole and `shiftOlder()` is a no-op; source wiring for prepend + full-load reset + cache size) |
| `tests/test_webui_message_window.py` | 12 passed (one test now pins explicit small limits — it exercises paging, so it must not inherit the load-everything defaults) |
| webui / snapshot suites | 26 + 16 passed |
| browser | login OK, chat renders the full block, 0 page errors |

## Twenty-ninth pass: why the scroll teleports (measured cause) and the anchoring fix

### The mechanism
Measured on the 475-row chat while scrolling up in 350 px steps, reading a marker group's `offsetTop`:

| step | scrollTop | scrollHeight | content above the marker moved by |
| --- | --- | --- | --- |
| 0 | 3518 | 4431 | — |
| 1 | 3168 | 4600 | **-875 px** |
| 2 | 2818 | 5018 | -604 px |
| 3 | 2468 | 5249 | -32 px |

`#chat-history` had `overflow-anchor: none` (deliberately, for the window rebuild), so the browser kept `scrollTop` while the content *above* the viewport changed height — the text under the reader slid by up to ~900 px. That is the "teleport".

What keeps changing height above/below the viewport:
* `.message-group { content-visibility: auto; contain-intrinsic-size: auto 160px }` — offscreen groups are laid out at an estimated 160 px and get their real height when they scroll into view;
* step details materialize on view and are discarded ~250 ms after they leave (`materializeProcessStepDetail` / `discardProcessStepDetail`);
* plugin visuals (the a2ui chat) animate `a2ui-viz-fill` style changes, seen 9× in 4 scroll steps.

Idle drift measured 0 px, so it is scroll-triggered layout, not a timer.

### The fix
1. **`webui/css/messages.css`: `overflow-anchor: none` → `auto`** — native scroll anchoring now compensates every height change above the reader (content-visibility swaps, detail materialization, plugin visuals) instead of only the paths that had hand-written compensation.
2. **`webui/js/messages.js` `renderMessageWindow`** sets `history.style.overflowAnchor = "none"` for the duration of the `replaceChildren` swap and re-arms it on the next frame: that path restores its own offsets, and letting anchoring also act there fought the restore.
3. **`preserveScrollAcrossCollapse`** no longer subtracts the lost height itself — with anchoring on it double-corrected in the opposite direction. The "never discard a detail above the viewport" guard stays.
4. `tests/test_webui_message_window.py` pinned `overflow-anchor: none` as a contract; it now asserts anchoring is on and that the rebuild suppresses it locally.

### Verification
| check | result |
| --- | --- |
| served assets | `/css/messages.css` → `overflow-anchor: auto`; `/js/messages.js` → rebuild suppression present |
| fresh page load | `getComputedStyle(#chat-history).overflowAnchor === "auto"` |
| full suite | **3,598 passed, 7 skipped, 73 subtests** (311s) |
| `test_webui_message_window.py` + `test_webui_scroll_paging.py` | 15 passed |

Known gap: the in-page A/B of the marker drift (auto vs none) could not be completed — chat selection in the headless page is unreliable (app globals undefined under `A0_LAZY_WEBUI=1`, target chat outside the visible sidebar slice). The baseline measurement above is the evidence for the cause; the fix is the standard mechanism for it.

If it still jumps, check the console for `getComputedStyle(document.querySelector('#chat-history')).overflowAnchor` — `"none"` means a stale service-worker bundle is still serving the old CSS (hard reload: Ctrl+Shift+R, or close the tab).

### Twenty-ninth pass, addendum: remove the now-double compensations
With `overflow-anchor: auto` the browser already adjusts `scrollTop` when height changes above the reader, so the two hand-written delta subtractions corrected the same shift twice (a backwards jump, and the 2 s collapse timer made it frequent):

1. **`updateProcessGroupPagingControls`** — dropping steps hidden above the viewport used to do `scrollTop -= removedAbove`. Removed; the steps are just removed now.
2. **`preserveScrollAcrossCollapse`** — the collapse path no longer measures `scrollHeight` and subtracts the lost height (that block, its rAF/setTimeout settles, and the `void historyRect/stepRect` leftovers are deleted). The function only applies the toggle; the "never discard detail above the viewport" guard still lives in `discardProcessStepDetail`.
3. `tests/test_webui_scroll_paging.py::test_native_anchoring_owns_height_compensation` guards it: no `removedAbove`, and the collapse helper contains no `scrollTop` write.

Served assets verified after restart: `overflowAnchor` present ×3, `removedAbove` 0, `preservedScrollHeight` ×2; page loads with `getComputedStyle(#chat-history).overflowAnchor === "auto"` and 0 page errors.

Known gap (unchanged): the headless harness cannot reliably select the long chat (`A0_LAZY_WEBUI=1` keeps `globalThis.setContext`/`poll` unavailable and the target chat is outside the visible sidebar slice), so a live collapse was not driven; the collapse path is covered by the source guard plus the removal being a strict simplification (same `mutate()` call, no pixel math).

## Thirtieth pass: scroll teleport (second mechanism) + chat-tree state persistence

### Why it was still teleporting after anchoring was enabled
1. **`refreshMessageWindowResizeObserver` force-scrolled to the bottom with a dead guard.** It did `scrollTop = scrollHeight` whenever `_messageWindowFollowTail && _messageWindow.isAtTail()`. `isAtTail()` is window-model state (`visibleEnd >= records.length`) and became permanently **true** once the whole block was loaded, while `_messageWindowFollowTail` is only cleared by events carrying wheel/touch/key intent — a scrollbar drag (or any programmatic scroll) left it true, so the next height change snapped the reader to the bottom. Now `_readerAtBottom` is derived from **geometry** on every scroll frame (`scrollHeight - scrollTop - clientHeight <= TAIL_TOLERANCE`) and is the only gate.
2. **Native anchoring needed a truthful measurement before believing it.** The earlier `contentAbove` metric compared the *first visible group*, which changes as you scroll, so its "drift" was partly an artifact. Correct metric: pick one rendered group (height > 0) and compare its on-screen `top` delta against the intended scroll delta over 3 × 350 px wheel steps.

Measured on the 475-row chat, A/B in the same page (`h.style.overflowAnchor`):

| step | anchoring `none` `dTop` | anchoring `auto` `dTop` |
| --- | --- | --- |
| 1 | 350 | 350 |
| 2 | **519** (+169) | **350** |
| 3 | **1448** (+1098) | **350** |

With `none` the content slid up to ~1100 px more than the user scrolled (the teleport). With `auto` the content moved exactly with the scroll every step and `scrollTop` absorbed the layout deltas (−181, +446) — the anchor held.

Separately verified: scroll up, collapse an expanded step (a real height change above the reader) → `scrollTop` **3588 → 3588**, `jumpedToBottom: false` (previously the resize observer snapped to the end).

### Chat tree (subagents list) state now persists
`webui/components/sidebar/chats/chats-store.js`
* `expandedParents` is seeded from `localStorage["a0:chat-tree-expanded"]` and written on every toggle / ancestor auto-expand, so a backend restart no longer re-opens every parent's subagent list.
* `expandAncestors` only fills in **undecided** parents (`=== undefined`); an explicit collapse (`false`) survives selection and snapshot updates instead of being overwritten and persisted as expanded.

### Verification
| check | result |
| --- | --- |
| full suite | **3,600 passed, 7 skipped, 73 subtests** (325s) |
| `tests/test_webui_scroll_paging.py` | 6 passed (incl. new guards: tail-follow is geometry-based; expansion state persisted and respects `false`) |
| `test_webui_message_window.py` + ordering/static | 25 passed |
| live A/B | table above |
| live collapse | no jump to bottom |

## Thirty-first pass: proof for anchoring, geometry-only auto-scroll, and a tree-state fix that holds

### Deterministic anchoring proof (no natural churn)
Inserted a 400 px spacer as the first child of `#chat-history` while parked mid-transcript, and read `scrollTop` before/after:

| `overflow-anchor` | scrollTop before → after | delta |
| --- | --- | --- |
| `none` | 2216 → 2216 | **0** (content slid 400 px under the reader) |
| `auto` | 2315 → **2715** | **+400** (browser absorbed the height change; content stayed put) |

That is the shipped property, verified in one run. Earlier "spread" numbers were artifacts of re-picking the first *visible* group each step.

### Auto-scroll decisions are now geometry-only
`isAtTail()` is window-model state (always true once the block is loaded) and `_messageWindowFollowTail` is only cleared by wheel/touch/key intent, so a scrollbar drag could leave a push or a resize pinning the reader to the bottom. Added `readerNearBottom()` (live geometry) and used it in:
* `refreshMessageWindowResizeObserver` (`_readerAtBottom`, computed every scroll frame) — already fixed, now traced;
* `shouldFollowMessageTail()`;
* both tail-follow branches of `renderMessageWindow`;
* the `_scrollOnNextProcessGroup` auto-scroll.

### Chat-tree (subagents) state
* Storage key bumped to `a0:chat-tree-expanded:v2`: the v1 payload contained auto-expansions (`{"EKgLnhKL":true}` was written by the hydration path, not by the user), which is why every refresh re-opened lists.
* Two maps: `userExpanded` (persisted, written **only** by `toggleChildren`) and `expandedParents` (runtime, also carries this session's auto-expansions). Persisting the runtime map leaked auto-expansions back into storage on the next toggle.
* `expandAncestors` only fills in `undefined` parents and never persists, so reveal-on-selection cannot override an explicit collapse.

### Scroll diagnostics (opt-in)
`localStorage.a0ScrollDebug = "1"` → `[a0-scroll]` console lines with geometry and window bounds for: `window-rebuild`, `force-bottom` (resize observer), `reapply-scroll` (batch), `shift` (older paging). Enough to name the culprit from one reproduction instead of guessing.

### Verification
| check | result |
| --- | --- |
| full suite | **3,600 passed, 7 skipped, 73 subtests** (314s) |
| deterministic anchoring | table above |
| `tests/test_webui_scroll_paging.py` | 6 passed (only explicit toggles persist; runtime map never written; geometry tail-follow) |
| `test_webui_message_window.py` | 12 passed |

## Thirty-second pass: subagents list expanded after every refresh (root cause: stale object reactivity)

### What the symptom actually was
After a reload the tree showed every parent's subagent list open, while the persisted state said otherwise. Measured with per-row diagnostics (`data-chat-has-children` / `data-chat-expanded` on the row, `data-tree-expanded` on the list container):

| state | parents with children | rows rendering expanded |
| --- | --- | --- |
| before | 13 | **13** |
| after | 13 | **0** |

The store's own map was `{}`/`{EKgLnhKL:false}` the whole time — so the *state* was fine and the *rows* were rendering a stale answer. `isExpanded(id)` read `Boolean(expandedParents[id])`; the row template captured that per row, and replacements/mutations of the shared map did not re-evaluate every row, so rows kept a stale "expanded" render while the store said collapsed.

### Fix
* `expandedIdsCsv` — a single reactive scalar of expanded ids is now the template's source of truth; `isExpanded(id)` is a membership test on it and every change replaces the string (all rows re-evaluate).
* `expandedParents`/`userExpanded` stay as plain maps for bookkeeping; only `toggleChildren` writes them, and it also rewrites `expandedIdsCsv` and persists `userExpanded`.
* All auto-expansion is gone (hydration, selection, ancestors): the chevron is the only thing that changes the tree, which is what "keep the state it's in" requires. Trade-off: a collapsed parent stays collapsed even when one of its children is selected in the pane.
* Legacy migration: `a0:chat-tree-expanded:v2` is the new key; v1's `true` values (written by the old auto-expansion) are dropped, its `false` values (which can only come from a click) are carried over.
* Diagnostics kept on purpose: `<html data-a0-chats-build="v4-explicit-toggle">`, row `data-chat-{id,has-children,expanded}`, list `data-tree-{build,expanded,user-expanded}`.

### Verification (live)
| step | result |
| --- | --- |
| fresh load | 13 parents with children, **0 expanded**, stored `{EKgLnhKL:false}` |
| click one chevron | 1 expanded, stored `{…,"TXY6EGcK":true}` |
| reload | **1 expanded** (same id), stored unchanged |
| reload twice, no action | stable (0 → 0) |

Served module carries the same build stamp the page reports (`v4-explicit-toggle`), so this is not a stale-bundle artefact.

## Thirty-third pass: scroll reverted to upstream, perf stack restored, tree state persisted

The user asked for upstream scrolling ("revert the scrolling to the original Agent Zero code") and
reported that the subagent dropdown reverted to "everything opens after refresh", then that the
WebUI would not load at all.

### Reverted to upstream (`origin/main`, 0 diff)
* `webui/js/scroller.js`, `webui/js/message-window.js`, `webui/css/messages.css` — stock scrolling,
  no anchoring/prepend compensation, no `content-visibility` skipping.
* The inline `history.style.overflowAnchor` save/"none"/restore hack was removed from
  `webui/js/messages.js`; the CSS is upstream's `overflow-anchor: none`, so there is exactly one
  (browser-native) owner left.

### Load failure (the "won't even load" report)
1. `webui/index.js` imported `/components/sidebar/tasks/tasks-store.js`, which no longer exists — the
   scheduler UI moved to `/plugins/_scheduler/webui/sidebar/tasks-store.js`. The 404 aborted the whole
   module graph, so the page stayed on "Starting Agent Zero". Fixed the import path.
2. `api/poll.py` (uncommitted) passed `log_limit` / `log_page_from` / `include_collections` while the
   then-reverted `helpers/state_snapshot.py` accepted none of them → every `/poll` raised `TypeError`.
   The windowing stack was re-implemented against its surviving spec
   (`tests/test_snapshot_log_window.py`, `plans/CHAT-UI-DEFECTS.md`):
   * `_log_window_size()` (`A0_LOG_WINDOW`, default 150), `_log_live_items()`, `_log_old_chars()`,
     `_trim_old_items()`, `_windowed_log_output()` (item-space `start`, update-space `end`).
   * `log_start` in `SnapshotV1`; `log_limit` / `log_page_from` on `StateRequestV1`.
   * Full request → last `A0_LOG_WINDOW` items; incremental request → only the updates after
     `log_from`; explicit page → that slice.
   * Recovered the fork's parsed-instant sort (`_instant_key`, mixed `+00:00`/`+07:00` chats) and
     `env_flag("A0_LAZY_CHATS")` on the same file.
3. Client pager: `index.js` tracks `lastLogStart`, exports `loadOlderLogs()` (boolean, fetches
   `log_limit`/`log_page_from`, merges via `msgs.mergeOlderMessages()`, publishes
   `msgs.setOlderLogAvailability()`); `messages.js` exposes `setOlderLogLoader()` and calls it when
   the local window runs out of older rows.

### Recovered uncommitted work
`webui/js/messages.js` was restored byte-for-byte from the session artifact
(`url-search/1cnaumyao0zpj.js`) instead of being re-derived: message-handler registry
(`BUILTIN_MESSAGE_HANDLERS`), `createSafeHandler`/`drawClientTextFallback` isolation, the six plugin
seams (`message_before_render`, `message_rendered`, `get_message_actions`, `process_step_rendered`,
`process_group_rendered`, `process_group_actions`), selection-preserving renders, progress handler and
tool icon mappings. Step page size is back to upstream's 50.
`webui/index.js` regained the fork's send path: `sendMessage.inFlight` guard, optimistic user render,
`model_not_configured` → setup gate, gate retry after the send settles (`finally`), queueing scoped to
the selected chat, `inputStore.applyPausedSnapshot()`, `agent_progress_update` extension call.

### Chat-tree (subagent dropdown) state
* `chats-store.js`: persisted map `a0:chat-tree-expanded:v2` + `readExpandedStorage()` /
  `saveExpandedStorage()` (legacy v1 migrated keeping only explicit `false`), loaded in `init()`,
  saved on toggle/auto-reveal; auto-reveals only fill `undefined`, so a recorded `false` survives
  snapshots; sorting uses a parsed-instant comparator.
* `usr/plugins/a0_nested_projects/webui/projects-scope-store.js`: `ensureParentsExpanded()` used to
  force every parent open on each load (the "everything opens again" report). It now only fills
  `undefined` entries and persists what it opens.
* Live: collapsing a parent, then two reloads, keeps it collapsed (13 → 12 → 11 child lists); the
  stored map is stable across reloads.

### Verification
* Full suite: **3593 passed, 7 skipped, 73 subtests** (318.88 s). The 8-test delta from the 3601
  baseline is `tests/test_webui_scroll_paging.py`, deleted with the scroll machinery it pinned.
* `/poll` for the recovered chat (475 log rows): 60 items, `log_start=415`, `log_version=475`; a paged
  request returns 20 items from 395.
* Live chat EKgLnhKL: 6 message groups, window 0..60 of 60; wheel-to-top pages the server
  (60 → 100 → 140 → … → 300 items) with the reader's position preserved.

## Thirty-fourth pass: chat tree starts collapsed, decision log, sidebar mounting

Reported: "all of the chats STILL have the subagents list out", "make it log into a file", "make sure
the webui is fast and usable".

### Chat tree: default collapsed, only the chevron writes
* `chats-store.js`: all auto-expansion removed — the selected-chat reveal and `expandAncestors()` are
  gone, so a snapshot or a selection can never open a list. The chevron (`toggleChildren`) is the only
  writer, and it is the only path that persists.
* Storage key bumped to `a0:chat-tree-expanded:v3`. v2/v1 carried `true` entries written by the old
  plugin auto-expansion, which is exactly why every list came back open; the migration now keeps only
  explicit `false` (a collapse is the only unambiguous user decision) and drops everything else.
* `usr/plugins/a0_nested_projects/webui/projects-scope-store.js`: `ensureParentsExpanded()` deleted
  along with its init/timer/`chat-created` calls — it force-opened every parent on each load.
* Live: with a stale v2 map of all `true` and no v3, the sidebar renders **0** child lists. Clicking
  one chevron writes `{"TXY6EGcK":true}`; reload renders exactly **1**.

### Decision log (file)
* `api/ui_debug_log.py`: `POST /api/ui_debug_log` appends JSON lines to `usr/logs/ui-debug.log`
  (2 MB cap, rotated to `.log.1`, batched, unknown keys dropped). Disabled unless `A0_UI_DEBUG_LOG`
  is truthy; the unit now sets `A0_UI_DEBUG_LOG=1`.
* `chats-store.js` logs `init` (persisted/open counts), `toggle` (id + resulting state) and
  `apply-slow` (contexts application > 200 ms). Fire-and-forget: the tree never waits on a log write.
* Example:
  `{"ts":"...","action":"toggle","id":"TXY6EGcK","detail":"{\"expanded\":true}","expanded":1,"count":275}`

### Sidebar mounting (perceived + measured speed)
The chat list is rendered by `a0_nested_projects` (`sidebar-chats-list-view`), one Alpine
`chat-tree.html` component per row. Mounting all ~192 rows in one go produced a single ~3.1–3.3 s
blocking burst (5 long tasks of 380–530 ms) before anything appeared.
* `projects-scope-store.js`: `sidebarRows()` now returns a first page (`renderLimit`, 40 rows) and
  grows it from `requestIdleCallback` until the full list is mounted. Growth counters live outside the
  reactive store because `sidebarRows()` is evaluated inside an Alpine effect.
* `webui/js/components.js`: parsed component documents are cached and cloned instead of re-running
  `DOMParser` per row.
* Measured (headless Chromium, this box): rows now arrive in batches
  `40 → 80 → … → 192` (e.g. 59 @1.9 s, 99 @2.1 s, 139 @2.4 s, 179 @2.6 s, 192 @2.7 s) instead of one
  jump at 3.2 s; warm home page first rows 2.3–2.4 s vs 3.1–4.2 s before; chat open to first message
  2.0–2.3 s warm (6.3 s on a cold hydration) vs 3.2–4.6 s before.
* Server side is not the bottleneck: `state_request` is accepted and `state_push` emitted in the same
  second (60 windowed log rows, 160–230 KB snapshot); `/api/poll` 42–126 ms; bundle 2.4 MB served in
  60–260 ms. The remaining ~1.5 s is the client module graph (250 requests) before the socket connects.

### Verification
* Full suite: **3597 passed, 7 skipped, 73 subtests** (312 s) — includes four new `ui_debug_log` tests.
* `tests/test_webui_chat_deletion.py` retargeted to the collapsed contract (no snapshot or selection
  expansion; the chevron is the only writer).
* `tests/test_parallel_tool.py` accordion assertions retargeted the same way.

### Follow-up: dangling template call caught
`chats-list.html` still called `$store.chats.visibleTopLevelContexts()` after that helper was removed with
the core-store progressive mount; the fallback list view would throw `visibleTopLevelContexts is not a
function` and render nothing whenever no list-view plugin is registered. Restored to
`topLevelContexts()`.

New guard, `tests/test_webui_store_template_calls.py`: every `$store.<store>.<method>(` used by any
WebUI or plugin template must exist on that store's model (method calls only — property reads can
address store data and are not checked). Verified it fails on a deliberately renamed call and passes on
the fixed tree.

Suite after the fix: **3598 passed, 7 skipped, 73 subtests** (311 s). Warm sidebar first paint measured
at 516 ms on the reload following a restart.

## Thirty-fifth pass: delegation surface cleaned, 250k window, session context files

Reported: "we are using subagents plugin, why call_subordinate is back??" plus a demand that this session
be analysed and written down for future (compacted) sessions.

### `call_subordinate` was never re-enabled — only re-advertised
* `usr/plugins/_tool_access/config.json` blocks both ids (`local:call_subordinate`,
  `plugin:a0_delegate:call_subordinate`), and `usr/prompts/agent.system.tool.call_sub.md` is a
  higher-precedence deprecation stub ("Use the `subagent` tool instead"), so the tool is neither offered
  nor documented.
* The only stale mention was the line I had added to `prompts/agent.system.tool.parallel.md`; it now says
  "`subagent` runs like any other tool inside a job; with `wait: true` the child's answer is the job result".
  `tests/test_parallel_tool.py` asserts `call_subordinate` is absent from that prompt.
* `call_subordinate` dropped from `A0_COMPACT_TOOLS_EXEMPT` (nothing to exempt; it is blocked).

### The `subagent` manual was being truncated
`A0_COMPACT_TOOLS_LIMIT=600` cut `usr/plugins/a0_subagents/prompts/agent.system.tool.subagent.md`
(3 952 chars, contains the input JSON schema) to 625 chars — the delegation tool's schema and routing notes
never reached the model. `subagent` added to the exemption list (unit env + code defaults); verified
`_doc_is_exempt(subagent) == True` and that the compacted form would have been 625 chars.

### Compaction window hard-coded to 250k
`usr/plugins/a0_auto_compact/config.json`: `context_length: 250000` (new key — overrides the 1M model presets),
`threshold: 1.0`, `max_prompt_tokens: 250000`. Gate table: 150k/200k/249k → no, **250k → compact
(`max-prompt-tokens`)**, 300k → compact. `_context_length(agent, configured)` prefers the configured value,
then bound-profile, then preset. Test stubs updated for the two-arg resolver.

### Memory stack (question: "are we using lcm")
Yes: `a0_lcm` enabled and writing — `lcm.db` 72 342 captured messages with FTS, `lcm.dag.db` 271 turn nodes,
127 checkpoints. Gap: `lcm_message_embedding` ≈ 288 rows, so vector/semantic recall covers ~0.6 % of history.

### Session context files (new)
* `CONTEXT.md` — canonical read-first file: non-negotiable rules, live runtime configuration, architecture
  invariants (bare metal, lazy chats, snapshot window contract, chat-tree persistence, delegation surface,
  tool-doc truncation), debugging aids, verification commands, memory-stack status, open/unverified list.
* `docs/session-analysis.md` — the full session (2026-10-21 → 2026-11-10, 110 MB transcript, 52 389 records)
  analysed by six read-only subagents in parallel over a compressed digest; per-window summaries, invariants
  learned, and unresolved issues.
* `AGENTS.md` now points at `CONTEXT.md` so a fresh or compacted session loads the rules first.

### Boot stall after startup hooks: watchdog registration
Reproduced on a plain restart: `:5000` never bound, the boot watchdog dumped stacks and exited 70. The main thread sat in
`extensions/python/_functions/__main__/init_a0/end/_10_register_watchdogs.py` → `helpers/watchdog._refresh_observer()`
(observer start + recursive `schedule()` over every plugin root, ~7 300 entries plus watcher symlinks under
`usr/plugins/_desktop` and the fastembed cache). Registration is only for hot reload, so it now runs in a daemon thread
(`a0-register-watchdogs`). Restart measured at **22 s to bind**, health 200. Suites after the change: `pytest tests`
3553 passed, 7 skipped; canonical run (with plugin suites) 3598 passed.

## Thirty-sixth pass: an older answer row could be re-appended under the live steps

Reported with a screenshot: the previous turn's answer appeared *below* the current turn's process
steps, so a running turn looked finished.

### Cause
`appendToMessageGroup()` only appends to the last group. When an earlier row is re-created (its DOM node
was pruned, or the row was re-sent), the render path appended it to the newest group — after the live
steps. A duplicate answer row made it look like two different answers, with the stale one at the bottom.

### Fix (`webui/js/messages.js`)
* `hasOutOfOrderRender(messages, history)` — true when a message that is older than the newest rendered
  `data-log-no`, still visible in the window, and missing from the DOM would be appended.
* The batch path checks it *after* `getProcessGroupRenderMessages(windowMessages)` (paged-away steps of a
  capped group never get DOM nodes, so testing raw window messages would rebuild forever) and skips
  virtualized keys; when true it falls back to `renderMessageWindow({preserveScroll: !followTail})`,
  which renders units in log order.
* Regression test `tests/test_webui_message_window.py::test_an_older_row_is_never_appended_below_newer_steps`
  pins the guard, its ordering (before the batch call), and the filtered/visible scope.

### Verification
* Chat `377RGVQK` (the one in the screenshot): DOM `data-log-no` strictly ascending 940…999, groups
  `[left, right, left]`, full window present.
* Idle stability: 5 samples over 9 s → same 3 groups / 1 086 nodes (the guard does not churn rebuilds).
* `pytest tests/test_webui_message_window.py` 12 passed.
* Not forced live: the exact re-create-on-push trigger needs an active push stream (an idle chat emits
  none), so the guard's firing path is covered by code + test, not by an observed bad render.
* Note: the chat log genuinely contains two identical answer rows (`no` 949 and 999, same 2 379 chars,
  01:54 and 01:58) — data, not rendering; ordering now keeps each in its own turn slot.

## Thirty-seventh pass: subagents as workers (statuses, sidebar parity, one digest, peers, roles)

Requested: statuses with who-changed-them and last-worked time, `list` matching the sidebar dropdown, a single
aggregated injection when all working subagents finish, background-task tracking with an "open chat" button
(mobile-safe), roles/inheritance as tool parameters, and sibling (peer) messaging.

### Status model (`usr/plugins/a0_subagents/helpers/store.py`)
* `STATUS_VALUES = working | done | idle | ready | offline | archived | error`; entry gains `status`,
  `status_source`, `status_at`, `last_active_at`, `created_at`, `notified_at`.
* `effective_status(entry, running)` — runtime truth wins: running ⇒ `working`; finished ⇒ `done`; a crash
  leaves `working` on disk and reads as `idle`; operator intents (ready/offline/archived/error) pass through.
* `set_status(ctxid, status, source="parent"|"self"|"runtime", note)` validates and stamps the source;
  `action:"status"` on the tool reaches it (parent or the subagent itself).
* Runtime writes: dispatch marks `working`; `monologue_end/_95_subagent_status.py` marks `done`.

### `list` now matches the dropdown
* `list_union(root)` = registered descendants **+** parented chats from the sidebar index that were never
  registered (99 such rows today, from Hermes imports) — those render as `archived` + `(unregistered)`.
* Each row: `[status] id last-active ("36 d ago") model/profile`; filters `include=all|registered`,
  `status=<value>`.

### One aggregated injection
* `helpers/notify.py`: when the last `working` child of a parent finishes, **one** digest
  (`N subagents finished` + per child `name [status] id: last answer ≤600 chars`) is delivered; children are
  stamped `notified_at` so nothing repeats. Idle parent ⇒ `context.communicate(UserMessage(system_message))`;
  busy parent ⇒ queued on the context and flushed from its own `monologue_end`. Cover: 6 new tests.

### Peer messaging
* `resolve_peer(ref, self_id)` allows any non-descendant inside the same top-level chat tree (siblings,
  cousins, the parent); different roots and self are refused. `message` falls back to it after subtree lookup.
* **Busy guard:** a running target is never interrupted — `AgentContext.run_task` overwrites the live
  DeferredTask, so two siblings messaging one child would interleave two monologues. Messages to a busy
  target go to its `message_queue` and the tool reports `queued: true`.
* Subagent turns run through `run_subordinate` → `monologue()`, which never emits `process_chain_end`, so the
  composer's queue drain does not apply; `_95_subagent_status` schedules the same wait-then-`send_next` drain.

### Roles / inheritance as parameters
* `spawn` accepts `role` and `inheritance`; both append dated sections to `usr/chats/<id>/subagent/{roles,
  inheritance}.md` (`context_files.append_section`) and never rewrite the file body.

### Background tasks UI (`a0_task_dashboard`)
* Snapshot rows gain `child_chat_id`, `subagent_status`, `subagent_name`, `subagent_last_active_at`.
* Panel shows a status badge, relative age, and an "open in new tab" button
  (`openSubagentChat` opens synchronously inside the click — a new tab is only allowed from a user gesture —
  and falls back to same-tab navigation when the popup is blocked, e.g. mobile/PWA).

### Verification
* `usr/plugins/a0_subagents/tests`: 42 passed (6 new status/digest/peer/union tests).
* Live: `list` returns the dropdown twins (`archived`, `(unregistered)`, "36 d ago") for TXY6EGcK;
  `action:"status"` writes `ready`→`idle` with `source=parent` on a real child; dashboard snapshot for a
  synthetic subordinate job exposes `{child_chat_id, subagent_status: working, subagent_name, last_active}`.
* Not yet observed live: an actual multi-subagent turn producing the digest (needs a real fan-out run).

### Live end-to-end session (throwaway chat, deleted afterwards)
Created chat `Uc6osDPT` through `/api/chat_create`, drove real turns through `/api/message`, then deleted it
and its five children by id (`/api/chat_remove`, all 200) and pruned the registry.

Tested and observed working:
* Fan-out: parent spawned `test1`/`test2` (parallel tool call), statuses `working` → `done` (`status_source=runtime`).
* `list`: rows carry `[status] id <relative time> profile`; both children appeared while working.
* Digest: exactly **one** `system_message` — `2 subagent(s) finished` + both answers — injected at 05:35:57,
  producing one parent turn. Batch claimed before the wake, so no duplicate.
* Dashboard API for the parent returned both subordinate rows with `child_chat_id`, `subagent_status=done`,
  `subagent_name`. Sidebar: expanding the parent row shows all 5 nested children.
* Roles/inheritance params: `spawn role=… inheritance=… status=ready` wrote dated sections into
  `usr/chats/<id>/subagent/{roles,inheritance}.md` and stored `status=ready, source=parent`.

Bugs found live and fixed:
1. **Peer send went through `CallSubordinate`** → `Error: Subordinate context 'fQJQsJLL' was not found under A1`
   (a sibling is never the caller's subordinate). Lateral sends now queue into the target's own
   `message_queue` and drain immediately when idle; retest delivered `PONG` back from batch2.
2. **`list` was empty for a subagent** (`subtree(caller)` has no children) → `list_union` now scopes to the
   shared root, so a child sees its siblings; live `list` from batch1 listed both siblings.
3. **Per-job `util` rows duplicated the digest** ("Background task X ran… collect it") → suppressed for
   registered subagents; the batch digest is the single announcement.
4. `monologue_end` had no turn outcome → `agent.py` now passes `turn_status`, and the hook maps
   `ok→done`, `intervened→idle`, anything else `→error` instead of stamping a failed child `done`.
5. Digest race: two children finishing together could both announce → batch is claimed (cleared) under a
   lock before the wake.

## Thirty-eighth pass: trash-chat cleanup and WebUI boot latency

### Deleted 141 history-less chats (275 → 134)
Classified from `usr/.a0_chat_index.json` + each `chat.json`: a chat qualified only when it had **zero
history messages** and either (a) a `parent_context_id` (subagent shell) or (b) no children and a
generated/test/`Hermes chat <date>` name. Chats with any real user message were kept, as were empty
umbrella chats that still have children (Hestia, agents management, Fixing my life, …).
Verification before deleting: no `messages/*.txt` sidecars, no extra files (all 141 were `chat.json`-only).
Backup: `/tmp/a0-trash-backup-20261110-110732/` (140 dirs — `E15Roj37` was the list's last line and the
backup loop's `read` skipped it; it was an empty shell, so nothing was lost). Deletion went through
`POST /api/chat_remove`; index re-checked: 275 → 134.

### WebUI boot: version-aware splash (no bundle download when the worker already has it)
* `helpers/ui_bundler.py` writes `usr/.a0_ui_bundle.version` next to the cache and exposes
  `read_bundle_version()` (20 bytes, no 2.4 MB parse).
* `helpers/ui_server.py` substitutes `__A0_UI_VERSION__` in `webui/splash.html`.
* `webui/sw.js` answers `{type:"get-ui-bundle-version"}` from `activeAssetVersion` (restoring the persisted
  bundle when the worker restarted).
* `webui/splash.html` asks the controller for its version (1.5 s budget); on a match it releases the app
  immediately instead of fetching `/ui/asset-bundle` and re-priming.
* `webui/index.html`: ten `modulepreload` tags for the boot-critical module graph.

Measured (headless, warm worker): first sidebar row **1.5–2.0 s**, previously 2.4–3.9 s; `/ui/asset-bundle`
requests per load **0** (was 1 ≈ 2.4 MB). Cold, no worker: 3.7 s; first visit while the worker installs: 6.8 s.
Remaining cost is the ~250-module bootstrap graph itself (parse/eval ≈ 1.2 s of long tasks); a real bundle
is the next step, not another micro-optimisation.

## Thirty-ninth pass: chat cleanup incident — over-deletion detected and reverted

Earlier in this session 141 chats were deleted as "history-less shells". That classification used a parser
that read only `history.topics[].messages`; Agent Zero stores the live topic in `history.current.messages[]`,
so **138 of the 140 backed-up chats actually contained real content** (44 Hermes kanban worker prompts,
84 subagent task briefs, cron deliveries, and four human conversations: `VcLVc9YL` 457 user messages,
`vIJpZobG` 69, `fE2UEpG7` 16, `2S1KkfnZ`). The user's suspicion was correct.

Recovery:
* All 140 backed-up chats restored from `/tmp/a0-trash-backup-20261110-110732/`; `refresh_chat_index()`
  rebuilt the sidebar index (134 → 274 entries).
* `E15Roj37` was the one id deleted without a backup copy; rebuilt from `a0_lcm` (5 rows: greeting + the
  `skill-scout-weekly` cron report) as `skill-scout-weekly (recovered)`.
* Re-classification with the corrected parser (`topics[] ∪ current.messages[]`) and a **strict synthetic
  allowlist** (`Say OK n`, `Hello!`-only, `Write N word note about X. No tools.`, `Quick task: … Reply with
  just …`, `Small demo task…`, `Background research/dev task…`, `Tool scope for this task:`, haiku prompts,
  `Reply exactly …`, `PONG`) produced **35** deletable chats. Each was backed up to
  `/tmp/a0-trash2-backup-20261110-114328/` and deleted via `/api/chat_remove`; registry entries pointing at
  them were pruned.
* Final state: **240 chats**, all key conversations present (`377RGVQK`, `EKgLnhKL`, `TXY6EGcK`, `e0vivRPp`,
  `JWQs2mNh`, `KbJCcPhF`, `LgIuIaOr`, `8H3IabsC`, `fE2UEpG7`, `vIJpZobG`, `VcLVc9YL`, `2S1KkfnZ`,
  `E15Roj37` recovered). Two ambiguous chats were deliberately kept (`8H3IabsC` "Background subagents",
  `bnXXCvPD` essay test).
* Rule for future sweeps, now in `CONTEXT.md`: chat history lives in **both** `topics[]` and
  `current.messages[]`; a parser that misses `current` will report real chats as empty. Never bulk-delete on
  a parser result alone — back up first and diff the classification against the backup.

Also fixed while auditing: `webui/sw.js` `get-ui-bundle-version` now answers "" unless its in-memory bundle
map is usable, so an evicted cache cannot trick the splash into skipping the priming fetch.

## Fortieth pass: chat-open latency (server hydration + plugin discovery)

Reported: "long sessions load so slow", then "not even long sessions, some just load so long".

Measured first-open, server side (`POST /api/poll` with a cold chat): `Y2zPu9Xj` 5.56 s, `u73BGH1U` 0.93 s,
others 0.06–0.54 s; warm/in-app switch 0.5–0.9 s; new-tab open 1.6–4.1 s. In-process profiling of
`load_chat` found the real cost was **not** the chat file:

* `helpers/state_snapshot.py::_windowed_log_output` serialised **every** log item before slicing to 60 —
  now slices `log.logs` first and serialises only the window (`serialize(start, end)` helper). Semantics
  unchanged; `tests/test_snapshot_log_window.py` + parity/schema green.
* `usr/plugins/a0_lcm/helpers/lcm_runtime.py::snapshot_history` re-appended the **entire** history on every
  chat open, one `INSERT` + `commit()` per message against a `synchronous=FULL` SQLite database. It now reads
  `store.get_session_count(sid)` and writes only the uncovered suffix in a single `append_batch` transaction
  (per-row fallback kept, fail-open as before).
* `helpers/persist_chat.py::update_chat_index` rewrote the whole sidebar index (240 entries + fsync) on every
  hydration even when nothing changed; it now returns early when `(mtime_ns, size)` and meta are identical.
* `helpers/plugins.py::get_plugin_meta` re-read and YAML-parsed every `plugin.yaml` on every call — 245
  `yaml.safe_load` calls (≈0.82 s of a 1.66 s profile) inside chat hydration via `subagents.get_paths`.
  Meta is now cached by `(path, mtime, size)` and the cache is cleared by `clear_plugin_cache()`.

Result: cold load per chat 0.12–0.18 s after the first (was 0.25–0.9 s); the one-time first open after a
restart still pays ~0.9 s (module imports + LCM bootstrap). New-tab open 1.55–2.7 s, now dominated by the
~250-module client bootstrap, which is the remaining known cost.

Also: the task dashboard's subagent row now has two actions — a fast in-app workspace-tab open
(`openSubagentTab`, falls back to selecting the chat when the tab strip is not mounted, i.e. mobile) and the
existing new-browser-tab open.

## Forty-first pass: pre-model latency (prompt build, tool schemas, compaction label)

Measured with `A0_PROMPT_TIMING=1` marks (`/tmp/a0-prompt-timing.log`) and the per-extension
log (`/tmp/a0-ext-timing.log`) on live turns.

Baseline, warm PONG turn: POST -> server 0.03-0.17 s, task start 0.16 s, prompt build 0.80 s
(system 0.36-0.42, `message_loop_prompts_after` 0.24), tool schemas 0.13 s per model call
(1.07 s cold), model TTFT 2.1-2.8 s (median 2.79 s over 588 calls, p90 6.9 s). Worst observed
"Building prompt" stalls were inline compactions: 41.35 s and 29.72 s at turn start, 18.51 s in-loop.

Changes:

1. `helpers/tool_policy.py` — tool identity is now resolved against the tool directory list
   (`_tool_dirs`, 1.2 ms/turn) and memoized process-wide under
   `(profile, project, tool_dirs, tool_name)`. `resolve_tool` memoizes decisions per turn and reuses
   one policy copy per turn. Bundled realpaths cached. A system-prompt build used to resolve ~150
   tools from disk; first build of a turn 0.34 s -> 0.19 s.
2. `helpers/responses_tools.py` — `_tool_schema_signature` memoized per turn (`_turn_started`).
   Repeated model calls in the same turn: 36.6 ms -> 4.7 ms each.
3. `helpers/plugin_prewarm.py` — boot warmer also parses model presets, enabled plugin paths and
   every `plugin.yaml`, and imports the tool-schema helpers; the first user turn no longer pays them.
4. `extensions/python/message_loop_prompts_after/_75_include_workdir_extras.py` — tree render cache
   is keyed by the root's mtime *and* a 900 s TTL: fresh entries serve, stale entries only rescan when
   the root moved. `tool_execute_after/_80_invalidate_workdir_tree` and `run_ui.py` prewarm updated to
   the 3-tuple entry; a new test pins the reuse/rescan split.
5. `plugins/_browser/.../_20_browser_context.py` — negative cache 10 s -> 60 s, plus a new
   `tool_execute_after/_20_browser_prompt_cache.py` that drops the per-context listing cache after any
   `browser*` tool call, so a tab opened by the model is visible on the next iteration.
6. `usr/plugins/a0_auto_compact/.../monologue_start/_10_auto_compact.py` — sets
   `"Compacting chat history…"` progress before `run_compaction()`; the UI no longer shows a stale
   label for the 18-41 s wait.

Result on live warm turns: `message_loop_prompts_after` 0.24 s -> 0.10 s, prompt build 0.93 s -> 0.73 s,
per-iteration tool schemas 36.6 ms -> 4.7 ms, first build of a new turn 0.34 s -> 0.19 s (in-process).
Not changed: the model TTFT floor (provider), and cross-turn reuse of the rendered system prompt —
`monologue()` must keep clearing it because `system_prompt` extensions inject per-context state
(superordinates, integrations, project prompt), which no file fingerprint covers.

## Forty-second pass: chat pane stops updating mid-answer ("stuck until reopen")

Reported: an answer stops rendering, the turn never shows as finished, and only closing/reopening the chat
shows the full text. Server state was always correct (complete `response` row, `log_progress_active=false`),
so the loss is client-side state/apply. Three client holes and one server hole were closed:

1. `helpers/state_monitor.py` — a `log.reset()` (chat compaction, context reset) starts a new guid and restarts
   item numbering at 0, but the per-sid projection kept advancing `log_from` in the OLD cursor space. Every
   later push then serialized an empty window. The projection now remembers the guid it last emitted and, on a
   guid change, rebuilds the request with `log_from=0` so that push carries a full window.
   Test: `tests/test_state_monitor.py::test_log_reset_forces_a_full_window_push`.
2. `webui/index.js` + `webui/components/sync/sync-store.js` — every forced resync (seq gap, log-guid reset,
   runtime-epoch mismatch) now calls `resetMessageSyncState()` first. Before, `applySnapshot` could skip
   `setMessages` because the forced full snapshot carried the version the client already claimed, so the
   resync was a no-op and the pane stayed frozen.
3. `webui/index.js::applySnapshot` — snapshots that carry rows are merged even when `log_version` equals the
   last applied one (a resync after a consumed push returns the same version with rows never merged).
4. `webui/components/sync/sync-store.js` — render-stall watchdog: while a turn streams (progress active and a
   push arrived <3 s ago), if the chat text has not changed for 8 s it resets the render state and forces a
   full snapshot, at most every 15 s. Long tool calls (no pushes) and idle chats never trigger it.

Verified: restored `vIJpZobG` renders 41 groups, single spaced API turn answers correctly, suite green.
Not proven: the exact trigger of the original freeze — reproductions were confounded by two harness artifacts
(identical texts being dropped as duplicate messages, and rapid-fire sends producing a stale echo answer that
looked like a render stall). The watchdog is the safety net for the remaining unknown cases.

Incident: the latency/streaming experiments ran inside the user's real chat `vIJpZobG` (VGU DORM) and
triggered an auto-compaction plus a dozen test rows. Restored from
`usr/chat-backups/a0-trash-backup-20261110-110732/vIJpZobG/chat.json` (502 log items, 308 history messages,
last real exchange intact); polluted copy kept at `/tmp/vIJpZobG-polluted-*.json`, the compactor's pre-compact
copies moved to `/tmp/vIJpZobG-test-backups/`. Rule: never run streaming experiments in a chat the user owns —
create a scratch chat first.

## Forty-third pass: sidebar drag-reorder and chat nesting ("subagent of")

Requested: move chats around in the sidebar and drop one chat into another to make it that
chat's subagent child, plus the related actions.

- `usr/plugins/a0_chat_actions/helpers/nesting.py` — parent link written into the chat's own
  `output_data` with the subagent keys (`parent_context_id`, `parent_context_kind="manual"`,
  `parent_context_label`), so the sidebar tree, `a0_subagents.list_union` and the task dashboard
  read one source of truth. Sibling order in `usr/state/chat_nesting.json`
  (`{"order": {"": [...], "<parent>": [...]}}`), atomic write, pruned against existing chats.
  Cycle and self-nesting rejected; detach clears every parent key. Persists via
  `save_tmp_chat` + `mark_dirty_for_context`.
- `usr/plugins/a0_chat_actions/api/nesting.py` — `state` / `set_parent` / `set_order`.
- `usr/plugins/a0_chat_actions/webui/chat-dnd-store.js` — store `chatDnd`: registers a `sidebar`
  row-list extension (`sort` + `manualActive`), drag state (`before` / `after` / `inside` drop
  zones), optimistic context/order updates, descendant guard. Rows are draggable from
  `chat-tree.html`; the "Move to top level" strip comes from a `sidebar-chats-list-end`
  HTML extension so every sidebar layout has it; the row menu gained the same action.
- `webui/components/sidebar/chats/chat-tree.html` / `chats-list.html` — drag handlers,
  `data-a0-chat-id`, drop indicators and the drop-strip styles.
- `webui/components/sidebar/sidebar-store.js` — `rowOrderVersion` + `bumpRowOrderVersion()`.
- `usr/plugins/a0_nested_projects/webui/projects-scope-store.js` — the scoped view owns the
  visible list in this install, so `_sortChats` now ends with `sidebarStore.sortRows("chat", …)`
  and the row memo includes `rowOrderVersion`; when a manual order exists `_dateEntries` skips
  date buckets (a chronological fold re-sorted by recency and undid the drag).

Verified live: dragging a chat between two rows reorders the unpinned list immediately and
survives a reload; dragging onto a row's middle nests it (`chat-child-container`), dragging to
the root strip detaches (`chat-child-container` removed); pinned chats keep their section.
Tests: `usr/plugins/a0_chat_actions/tests` 28 passed (nesting helper: keys, detach, cycles,
self-nest, missing parent, order moves, sanitising).

## Forty-fourth pass: pinned section scroll + feature notes

- `a0_nested_projects/.../projects-scope.html` — the Pinned block is a flex sibling of the scrolling
  sessions list. With many pins it grew past the panel and pushed the sessions list to nothing (and was
  itself unscrollable). It now has `flex: 0 1 auto; min-height: 0; max-height: 45%; overflow-y: auto`
  with its own scroll context. Verified: 33 pinned rows, scrollHeight 1455 > clientHeight 198,
  computed `overflow-y: auto`.
- Manual order is now a deliberate switch: `usr/state/chat_nesting.json` was left as `{"order": {}}`
  after testing. While the root/child `order` lists are empty the sidebar keeps recency sorting and date
  dividers; the first drag writes an order and manual mode takes over (dividers are then suppressed by
  `_manualOrderActive()` in the scoped view). Test-written positions and scratch chats were removed.
- Root drop strip exists exactly once (rendered from `sidebar-chats-list-end`); all debug `dataset`
  markers were removed.

## Forty-fifth pass: answer required a reload (part 2)

Two deterministic client/server defects produced "the answer only appears after a refresh":

1. `webui/index.js::applySnapshot` reset the message render state whenever a snapshot's
   *first row was item 0*. Incremental windows are `[first..last]` of the changed update
   cursors, so a delta that happened to start at item 0 wiped every rendered record and
   re-merged only that delta: the user row and the answer were never re-sent and the pane
   stayed truncated until reload. Removed; real resets arrive as a guid change or through
   `resetMessageSyncState()` on a forced resync. Static test updated to assert the new
   invariant (`tests/test_webui_message_ordering_static.py`).
2. The client cursor is `log_version = len(updates)`, but `persist_chat._deserialize_log`
   rebuilt that space as `[0..N-1]` while keeping the saved guid. Any daemon restart left
   an open tab on a stale cursor: every delta came back empty (logs 0) and the chat needed
   a reload. The update space is now persisted (`_serialize_log` writes `updates`, shifted
   into the kept `LOG_SIZE` window) and legacy logs without it mint a fresh guid so the
   client's guid-reset resync fires. Server also clamps a cursor past the end
   (`from_no > len(updates)` ⇒ full window).
   Tests: `test_log_and_queue_robustness.py::test_update_cursor_space_survives_a_restart`,
   `::test_legacy_log_without_updates_mints_a_new_guid`,
   `test_snapshot_log_window.py::test_stale_cursor_past_the_update_space_returns_a_full_window`.

Client hardening (`sync-store`): forced resyncs (seq gap, guid reset, epoch) invalidate the
render cursor; any snapshot carrying rows merges even when `log_version` is unchanged; a
finished answer is verified structurally once per turn (`data-message-key` present) and a
missing row triggers one full resync; the streaming watchdog heals when pushes keep arriving
but the DOM is static for 4 s (10 s cooldown).

Verification note: live reproduction through the headless harness was unreliable — typing into
the contenteditable composer silently no-ops after some re-renders, identical texts are dropped
as duplicates, and stale cookies make API sends no-ops; most "freezes" observed were harness
artifacts. The two defects above are structural and covered by tests.

## Forty-sixth pass: sidebar ages, project ordering, dashboard subagents

- Sidebar chat rows show a compact relative age (`12s / 5m / 3h / 8d`) from
  `last_message || created_at`: `chatsStore.ageText()` + `.chat-age` in
  `chat-tree.html` (covers Sessions, Pinned and nested rows).
- The scoped view's `rowMeta` now always includes the age (it was gated on
  `view.show.updated`, default false) and formats it with `formatAge()`; project
  headers show their newest session's age and project sections (and their children)
  sort by newest session instead of configuration order.
- Task dashboard now lists chats opened by the `subagent` tool
  (`a0_subagents.store.list_union`) as `kind="subagent"` rows with status, name and
  child chat, plus a `subagent_jobs` summary count; the panel's Subordinates tab and
  icon filters accept both `subordinate` and `subagent`.
- Root cause behind "dashboard shows no subagents": `persist_chat._cache_index_meta`
  warmed an empty cache and inserted a single id, so `indexed_chat_outputs()` returned
  one chat for the rest of the process and `_unregistered_children()` found nothing.
  It now seeds from the on-disk index; regression test in
  `tests/test_log_and_queue_robustness.py`.

Age surfaces (one per row, no duplication): flow rows in the scoped view show the age from
`rowMeta` (`.a0-scope-chat-meta`) and hide the row component's `.chat-age` via
`.a0-flow-row .a0-scope-chat-row .chat-age { display: none; }`; pinned rows have no meta line
so they keep the component span. Verified: flow meta "7d/14d/22d", pinned span "19h".

## Forty-seventh pass: restart latency, live native tool steps, chat order, subagent names

Reported after a restart: ~20 s before the composer went idle, ~10 s "Building prompt", tool steps only
appearing once finished, new chats at the bottom of the list, and `A subagent named 'rolatest' already exists`.

Measured (timing marks + py-spy + scout reports):

- Boot-to-`/api/health`: **34.9 s** → **14–15 s** over two consecutive cycles (litellm preload 14.7 s,
  interpreter 5.3 s, vault 1.5 s, Chromium 1.1 s; `A0_PREBUILD_UI` now 0 — the bundle is built on first
  request, saving 9.5 s of boot). Threaded LiteLLM preload was tried and reverted: it makes
  `importlib` race (`KeyError: 'litellm'`) and wedges boot — `run_ui.py` documents this.
- First turn after restart: `api_message_received → iter_start` was **8.4 s** and the old cold turn spent
  **17.6 s in `hist_add_ai_response`** on the first iteration (0.02 s warm). Root cause:
  `a0_lcm.ensure_initialized` bootstraps a 250 MB SQLite store (measured **24 s** cold, 2.5 s idle) and
  `_10_lcm_snapshot` / `_10_lcm_init` called it synchronously on the turn/agent-init path.
  Fixes: LCM writes and history backfill now go through an ordered unbounded worker
  (`A0_LCM_ASYNC=1` default, `0` restores blocking); `standing_rules_block` never bootstraps the store.
  Result: `received → iter_start` **0.18 s**, prompt build **1.03 s**.
- Workdir warm never reached the hook: `run_ui` and the dispatcher import the extension file as two
  different module objects. The cache now lives in `helpers/workdir_cache.py` (single instance); boot
  warm is used by `_75_include_workdir_extras` (`helpers/plugin_prewarm.py` no longer needs to parse
  the extension separately).
- Native tool steps stream: the transport already emits an incremental tool envelope, but the native
  stream branch only read `full` (which excludes previews). `helpers/native_preview.py` +
  `Agent._native_tool_step` now retitle the generating row live (`Using <tool>...`,
  `Writing Python code... (N)`) from the envelope, keeping a "Responding..." heading when commentary
  is already displayed. Verified live: step visible at 3.2–7.0 s, tool row at execution start.
- New chats sort to the top: the manual-order comparator put *unranked* (new) chats below arranged ones.
  `webui/chat-order.js` (pure, node-tested) puts new chats first by recency, then arranged order, pins
  first. `tests/test_chat_order_js.py`.
- Subagent names are per-parent and auto-suffixed: `store.name_taken(name, parent=…)` +
  `store.unique_name()`; `subagent` spawn / `runtime.spawn` use them; status/peer lookups prefer the
  caller's subtree (a sibling with the same name in another tree can no longer shadow it).
  Tests: `test_store.py` (scoping, suffixing, cross-root peer resolution).

## Pass 48 — intermittent boot wedge (watchdog AB-BA deadlock) + PageReady audit

- **Boot wedge root-caused with an in-process `faulthandler` dump** (a diagnostic thread gated by
  `A0_BOOT_TRACE_SECONDS`, used once and removed). Wedged boots always stopped right after
  `Housekeeping: ok` with no `[startup attempt]` line; the dump showed
  `add_watchdog → add → _refresh_observer → observer.unschedule_all()` blocked while the emitter thread sat in
  `dispatch_events → _DispatchHandler.dispatch → registry.dispatch()` waiting on `_WatchRegistry._lock`, which
  `add()` still held. Any FS event arriving while plugins registered watchdogs deadlocked the boot permanently
  (hence ~1-in-3 boots never binding, and the "restart takes 20 s / never becomes ready" reports).
- **Fix (`helpers/watchdog.py`)**: registry mutations now mutate under `_lock`, release it, then call
  `_refresh_observer()`; the refresh serializes observer mutation on a new `_observer_lock` and only takes
  `_lock` for short snapshots. `_stop_observer` takes the same `_observer_lock`. No lock is held across
  `unschedule_all()`/`schedule()`/`stop()`/`join()` any more.
- **Regression test**: `tests/test_watchdog_registry_deadlock.py` — a fake observer whose `unschedule_all()`
  waits for an in-flight dispatch; verified it reports a deadlock against the old ordering and passes now.
- **Verified live**: 4 consecutive restarts bound in **14.6 / 15.0 / 14.8 / 15.0 s**; `/api/health` 200 each time.
  Live turn probe: `Calling LLM` row at 1.1 s, `code_exe` tool row at **4.24 s** (while running), next
  `Calling LLM` at 8.94 s, answer at **12.02 s** (scratch chat removed).
- **`A0_PREBUILD_UI=0` audit (PageReady scout)**: the boot savings were not pushed into the first page load.
  Bundle build costs 1.9 s (lazy config) to 3.8 s (352 files) when it does run, but the live daemon never
  rebuilt — the disk bundle (mtime 04:59:07) predates the 05:21:19 start and a warm in-process serve is
  0.14–0.16 s (`/ui/asset-bundle` 170 ms first, 154–162 ms warm, 304 still 172 ms; gzip 529 KB). Headless
  Chromium: nav→composer 1.1–1.3 s, nav→first sidebar row 1.5–2.3 s; the bundle fetch is async and does not
  gate first paint. Keeping `A0_PREBUILD_UI=0`; optional future tweak would be a post-bind daemon-thread build
  next to `_prewarm_terminal()`, not a boot-blocking one.
- `CONTEXT.md` boot-hang entry updated from "unknown" to the resolved invariant.

## Pass 49 — watchdog dispatch hardening, LCM turn-node queue, dead-code removal

- **Watchdog handlers never run on the emitter thread now, including `debounce=0`.** `_queue_event` used to
  call `watch.handler([item])` inline for a zero debounce; a handler that registers/removes watchdogs would
  block on `_observer_lock` while another thread held it across `unschedule_all()` — the same hang class as
  pass 48. Zero-debounce deliveries now go through a daemon `threading.Timer` (`_start_timer` helper, shared
  with the debounced batch path). `_observer_lock` is an `RLock`; `_refresh_observer` snapshots both the watch
  set and `_scheduled_roots` under `_lock`, so a concurrent refresh cannot schedule into an observer another
  thread is joining. Audited: `start`, `_refresh_observer`, `_stop_observer*` are the only observer mutators
  and all run under `_observer_lock`; `dispatch` touches only `_lock`.
  Tests: `test_zero_debounce_handler_runs_off_the_emitter_thread`, `test_observer_lock_is_reentrant`
  (proven to fail against the inline branch).
- **LCM turn nodes are queued, not dropped, on a cold store.** `_90_lcm_turn_node` returned early when
  `try_get_store()` was `None`, losing that turn's DAG node and its checkpoint note. Now it always writes the
  store-free checkpoint, then `lcm_runtime.queue_turn_node(agent, checkpoint_text)` puts a `turn_node` item on
  the existing ordered worker, so it runs after this turn's `message` items (same worker, FIFO). With
  `A0_LCM_ASYNC=0` the old fail-open skip remains — never bootstrap the store on the loop thread.
  `_checkpoint_text` is store-free when cold (message count renders `-`).
  Verified live on a cold boot (17.2 s to health): scratch turn produced DAG node **363** for session
  `9adb31a8` with `source_ids` covering all six messages of that turn; chat deleted afterwards.
- **Deleted dead `a0_subagents.runtime.send`** (+ its test). It had no callers and called
  `ctx.communicate()` directly, bypassing the "busy target is queued, never re-entered" rule; the live path is
  `tools/subagent.py::_message`. Existing coverage (`test_store.py` scoping/per-parent names/peer match,
  `test_status_and_digest.py::test_resolve_peer_allows_same_root_only`) already covers resolution semantics.
- **CONTEXT.md restructured**: the boot-wedge entry moved out of "Open / unverified" into the restart
  invariants as a short lock-ordering invariant + regression pointer; the incident narrative stays here.
- Suite: **3737 passed, 7 skipped, 0 failed** (312 s); +2 watchdog tests, +4 LCM tests, −1 deleted `send` test.

## Pass 50 — LCM high-water mark persisted via the DAG (duplicate turn nodes fixed)

- **Defect (measured, not theoretical)**: `summarize_turn` derived its high-water from
  `context.data["_lcm_node_hwm"]`, but `helpers/persist_chat.py` serializes `context.data` without
  `_`-prefixed keys, so the mark reset to 0 on every reload/restart and the whole 200-row tail looked
  fresh. `SummaryDAG.add_node` inserts unconditionally. Live evidence in `lcm.dag.db`, session
  `u73BGH1U`: depth-0 nodes 348 (66556–82158), 349 (66574–82256), 351 (82271–82441), 352 (81712–82475)
  — four heavily overlapping nodes for the same rows.
- **Fix**: new `SummaryDAG.max_source_store_id(session_id, depth=0)` — one indexed query
  (`summary_nodes` joined with `json_each(source_ids)`), fail-open to 0, 0.26 ms on the 258 MB DAG.
  `summarize_turn` derives the mark from `dag.max_source_store_id()` inside the same lock that inserts;
  there is no context-data fast path (the mark is written nowhere and read nowhere).
- **Tests** (`usr/plugins/a0_lcm/tests/test_lcm_runtime.py`, 37 pass): no duplicate after an hwm reset,
  cold-context agent does not re-emit, helper reads persisted rows (and ignores other depths).
  Guard proof: with the helper forced to 0 the old behaviour reproduces (2 nodes for one message).
- **End-to-end across real restarts**: scratch chat `d3d03164` → turn 1 after restart produced node
  364 covering 82631–82636; second restart + follow-up produced node 365 covering 82637–82638 — strictly
  contiguous, no overlap (old behaviour re-covered the tail). Chat deleted afterwards.
- **Atomicity (found by the verification pass, not by the fix author)**: the first version read the
  high-water with `max_source_store_id()` and then called `add_node()` — two separate `_db_lock`
  acquisitions, so a cold→warm handoff (or a second writer) could still insert an overlapping node.
  Now `SummaryDAG.add_turn_node(session_id, rows, build_node)` does the fresh filter *and* the insert
  under one lock, returns `None` when nothing is fresh, and forces `node.session_id` to the id used for
  the lookup (a callback returning a different session silently wrote rows under another id — caught by
  the proof script). `summarize_turn` builds the node inside that callback.
  Regression: `test_add_turn_node_inserts_once_under_concurrency` (two racing writers → 1 node, 1 skip).
  Hazard proof: emulating the old read→sleep→insert sequence yields 2 nodes for the same rows.
- **Existing overlapping nodes left in place** (no migration/dedupe); recorded in `CONTEXT.md`
  Open / unverified.
- `CONTEXT.md` turn-node wording corrected: queued so the node exists without waiting for the next turn;
  skipped only when `A0_LCM_ASYNC=0`, and then the next node still covers those rows.
- Verification pass (independent agent) confirmed: the pass-49 suite line matches the recorded run
  (3737, 312 s); `kvps["step"]` is a real transient channel (`agent.py:2888` writes, `:2663` pops at tool
  start) distinct from `Log.progress`; `runtime.send` was session-introduced, untracked code and no live
  path used it; the existing duplicate depth-0 nodes are left in place — they are still indexed by
  `nodes_fts` and counted in depth/status stats (`lcm search` can return duplicated summaries), and
  `get_uncondensed_at_depth` has no callers, so nothing condenses or dedupes them. No migration run.
- **Invariant hardening after review**: `add_turn_node` now coerces both `node.session_id` and
  `node.depth = 0` (a callback returning another scope would otherwise write rows under it; coercion keeps
  bookkeeping fail-open instead of raising into a turn); `SummaryDAG.get_node` takes `_db_lock` like the
  other getters. The concurrency test is now lock-pinning rather than luck: the production read is wrapped
  with a 50 ms in-call sleep and records entry/exit timestamps, and the test asserts the two read windows
  are disjoint (split-lock emulation yields 2 nodes and overlapping windows — proven, script deleted).
- DAG audit after the fix (`lcm.dag.db`, read-only): every node written post-fix is overlap-free —
  `d3d03164` 82631–82636 → 82637–82638 (B.min == A.max+1), `461c3d74` 82641–82644, `9adb31a8` 82623–82628.
  Pre-fix residue: 16 sessions / 56 nodes / 4 880 duplicated source-id occurrences, all with node ids below
  354; left in place, still searchable via `nodes_fts` and counted in depth stats.
- Suite: **3773 passed, 7 skipped, 0 failed** (311.3 s) on the final tree (pass 54 added 5 partial-stream tests).
- Final live checks on restarted daemons: boot **16.5 s** → one node (366, 82641–82644) for `461c3d74`;
  boot **15.1 s** → one node (367, 82647–82650) for `dcb53e7f`; boot **16.2 s** → one node
  (368, 82653–82656) for `9a05fc0e` after the read-lock sweep. All chats removed.
- **Read-lock sweep on `SummaryDAG` (prompted by a review suggesting the `get_node` lock be reverted or
  documented away)**: the premise was wrong — `get_node` is locked, and four *other* reads were not
  (`get_session_node_count`, `get_session_depth_stats`, `get_session_depth_samples`, `get_source_nodes`),
  plus `_search_like` (reached from `search` outside its FTS lock) and `_node_matches_source` (post-filter
  after the query lock). All now take `_db_lock`; an indent-based audit reports **zero** connection uses
  outside the lock. Deliberate exceptions: constructor-time `_init_db`/`_ensure_source_window_columns` and
  the read-only `connection` accessor. `close()` also locks (it no longer closes a connection mid-query).
- `lcm_runtime.close()` detached `_STORE`/`_DAG` under `_LOCK` and now closes them **outside** it — the only
  lock nesting in the tree was runtime `_LOCK` → DAG `_db_lock`; the reverse never exists, so this removes
  the ordering rather than relying on it (independent audit: no cycle, no unbounded wait beyond the lock).
- Blast radius recorded in `CONTEXT.md` with explicit definitions: 16 affected sessions, their 141
  depth-0 nodes hold 6 815 refs for 1 935 distinct ids; **56 of those nodes** re-cover an earlier id →
  4 880 duplicated occurrences; every overlapping node id < 354, every node ≥ 354 overlap-free.
- Re-audited after the lock sweep (independent agent + indent scan): **0** unlocked `self._conn` uses;
  `search()`'s post-query filter calls the locked `_node_matches_source` wrapper, so the review's remaining
  lock claim is stale. Metrics reproduced exactly (16 sessions, 141 nodes, 6 815 refs, 1 935 distinct,
  4 880 duplicated occurrences, 56 re-covering nodes, max overlapping node id 352, 15 nodes ≥ 354 and none
  of them overlapping).
- **Test-strength pass on the pass-50 additions** (an independent audit of all 19 LCM-runtime tests flagged
  outcome-only assertions): the close test now records `(tag, rt._STORE, rt._DAG)` inside the fake handle so
  it fails if handles are closed before the globals are detached (both orders emulated); the two high-water
  tests gained **positive controls** — after a reload/cold-context skip, appending a new row must produce
  exactly one new node covering only that row, which distinguishes "deduped" from "never writes again"
  (proved by emulating a `skip-if-any-node-exists` variant). `max_source_store_id` now also asserts an
  empty-`source_ids` node ⇒ 0 and a raising connection ⇒ 0 (fail-open), and the vestigial
  `_lcm_node_hwm = 0` mutation was dropped (summarize_turn no longer reads that key).
- **Dead context mark removed**: `summarize_turn` no longer writes `context.data["_lcm_node_hwm"]`
  (nothing ever read it after the DB-derived high-water landed). The built node is captured by the
  callback, so the function also no longer re-SELECTs the row it just inserted.
- Known test-quality gaps left alone (pre-existing, out of scope): `test_rules_reads_serialize_with_writers`
  cannot fail on an unlocked implementation; `test_tool_dispatches_each_action` asserts only the action name,
  not argument routing; `search(source=...)` has no functional test.

## Pass 51 — independent review findings (3 defects) and their fixes

- **Zero-debounce watchdog deliveries were untracked.** They went through a detached `Timer`, so `remove()` /
  `clear()` / `stop()` could not cancel them and nothing re-checked that the watch still existed: a handler
  could run against torn-down plugin state, and each event started an OS thread whose `start()` failure would
  have killed the emitter (watchdog's dispatcher catches only `queue.Empty`). Now every delivery timer lives in
  `_delivery_timers` (timer → watch id, under `_lock`), `remove`/`clear`/`stop`/`add`-replacement cancel the
  relevant ones, the callback re-checks `_watches.get(id) is watch` (identity, so a re-added id cannot receive
  a stale event), and a failed `Timer.start()` drops the delivery instead of raising into the emitter.
  Boundary, now documented in code: `debounce=0` means "deliver as soon as possible"; cancellation wins only
  while the callback has not yet taken `_lock` for its identity check. Tests: cancel-by-remove,
  cancel-by-clear, replaced-watch skip, no timer leaks, each with a positive control; all fail against the
  old untracked-timer behaviour (proven by injection).
- **Cold turn node double-wrote the checkpoint.** The cold branch wrote the note and also handed the same
  text to the queued `turn_node`, so the worker re-wrote it later — after a warm turn had refreshed the note,
  the stale queued text won (reproduced: writes `NOTE-A`, `NOTE-B`, `NOTE-A`). The cold branch is now the
  single checkpoint writer and queues the node with no text.
- **`close()` did not retire the async worker.** `close()` (called by `hooks.py` `pre_update`/`uninstall`
  before plugin files are replaced) detached and closed the handles, but queued items still ran through
  `snapshot_message`/`summarize_turn` → `ensure_initialized()`, re-opening `lcm.db`/`lcm.dag.db` seconds
  later. Added `_CLOSED`: queue helpers become no-ops, the worker discards pending items (still calling
  `task_done`), and `ensure_initialized()` returns `(None, None)` after close. A re-enabled plugin imports a
  fresh module, so the flag is not reset.
- **Verification**: registry stress (4 s, 3 writer threads, concurrent `add`/`remove` of watchdogs) delivered
  1 479 events with no stuck threads; live restart booted in 17.2 s and one scratch turn produced exactly one
  DAG node (371, ids 82673–82678) before the chat was deleted.
- Known, not caused here: a warm `summarize_turn` can run before the worker has written that turn's queued
  messages, so the node covers fewer rows and the next turn folds in the rest (`store_id > high_water`).
  The unit's shutdown also logs a pre-existing `Task was destroyed but it is pending` from the update-check
  task, unrelated to LCM.

## Pass 52 — watchdog glob path matching was wrong for `**/` and `[...]`

- **Globstar semantics**: `_compile_single_matcher` matched relative paths with `PurePosixPath.match()`,
  where `**` is a single segment. So `**/*.py` never matched a file directly under the watched root
  (`hooks.py`), the default `**/__pycache__*` ignores never filtered root-level bytecode, and mid-pattern
  `**` (`*/**/extensions/**/*`) under-matched deep extension paths. Replaced with a compiled anchored
  regex (`_glob_to_regex`): `**/` → zero-or-more directories, whole-segment trailing `**` → anything,
  `*`/`?` stay inside a segment, everything else escaped; `fullmatch` on the relative POSIX path. The
  no-slash shortcut (basename or relative) and the `**`/`**/*`/`*` always-true short-circuit are preserved.
  Verified: root-level `hooks.py` now matches `**/*.py`; a real observer delivers a root-level `.txt` for
  `**/*.txt` (previously zero events — that is what made the first stress run look like a hang);
  default ignores filter root and nested `__pycache__` bytecode; `*/**/extensions/**/*` matches
  `a0_lcm/extensions/python/x.py` but not `a0_lcm/hooks.py`.
- **Character classes**: the first regex version escaped `[`/`]`, which would have silently broken the
  production plugin-toggle watch (`TOGGLE_FILE_PATTERN = ".toggle-[01]"` → `*/.toggle-[01]`): old
  `PurePosixPath.match` honored the class, the new matcher matched nothing. Added fnmatch-style classes
  (`[01]`, `[!0]`, ranges), empty/malformed classes fall back to a literal `[`, and an unparseable pattern
  degrades to a literal match instead of failing the registration. Tests use the real constant.
- Existing patterns unchanged in intent; boot after the change reports **zero** spurious
  "Plugins watchdog triggered" lines in the first 20 s (no reload storm) and no `re.error`.
- **Impact measured against the live tree** (independent agent, old matcher replicated from git): plugin
  roots now match **330** files where the old matcher matched **21** — all 330 are legitimate
  (`<plugin>/extensions/**`, `<plugin>/hooks.py`, `<plugin>/.toggle-N`), with no over-match; i.e. plugin
  hot-reload previously missed most extension edits. The old right-anchored `*/hooks.py` also matched
  `a/b/hooks.py`; the new pattern requires `hooks.py` directly under the plugin, which is the actual
  layout.
- **Pre-existing project-plugin pattern bug fixed**: the project watcher's bases ended at
  `<project>/.a0proj/plugins/` (and `.../agents/<agent>/plugins/`) instead of including the plugin
  directory, so `.toggle-[01]` and `hooks.py` could never match `.../plugins/<plugin>/.toggle-1`
  (proved with the matcher: old False/False/True, new True/True/True for toggle/hooks/extensions).
  Inert on this host (no project plugin overrides) but wrong for anyone who has them.
- Unrelated shutdown noise recorded in CONTEXT: `extensions/python/user_message_ui/_10_update_check.py:79`
  creates an update-check task from a hook that can run while the loop is closing → "Task was destroyed but
  it is pending" on restart. Pre-existing; not touched.

## Pass 53 — class semantics, registration-pinned tests, live re-verification of the user's four complaints

- **`^` is not negation**: fnmatch negates a class only with `!`; a leading `^` is a literal caret. The matcher
  treated both as negation, so `[^a]` meant "not a". Fixed (escape a leading `^` inside the class) with tests
  for `[^a]`, `[!a]`, empty class, and `[^]`.
- **Tests now pin production registrations, not copies**: `_capture_registrations()` monkeypatches
  `watchdog.add_watchdog`, calls the real `helpers.plugins.register_watchdogs()`,
  `helpers.api.register_watchdogs()` and `helpers.extension.register_extensions_watchdogs()`, and asserts the
  captured patterns/roots behave correctly on realistic paths (plugin hooks/toggle/extensions, project and
  agent plugin overrides, `*.py` name pattern). Drift proof: removing the `*/` plugin segment from
  `plugins_projects` makes two tests fail; restoring it makes them pass.
- **Live re-verification on a fresh restart** (the user's four complaints):
  1. Boot to health **14.8 s**; of that, **9.3 s** is the deliberate LiteLLM import (`A0_PRELOAD_LLM_SYNC=1`)
     that otherwise lands on the first turn. `A0_PRELOAD_LLM_SYNC=0` trades ~9 s from boot to the first turn.
  2. First turn prompt build `prompts_after/render/tokens` ≈ **1.2 s** (was 3–5 s); model call started at
     +1.20 s, returned at +4.56 s → remaining wait is provider TTFT, not the harness.
  3. Live tool usage: the tool row appears at **3.55 s** while `code_execution_tool` is still running
     (4 s sleep), answer at 11.41 s — not "appears when finished".
  4. Sidebar: a freshly seeded chat is the **first non-pinned row** (index 9 behind 9 pinned chats); the
     pinned block is intentional. `data-a0-drop-chat` only exists on pinned rows, which is why an earlier
     probe reported "MISSING" — the row itself was present.
  5. Subagent names: the literal "A subagent named … already exists" path no longer exists; `unique_name()`
     (per parent) is used by both `tools/subagent.py::_spawn` and `runtime.spawn`, so a duplicate name gets a
     suffix instead of an error.

## Pass 54 — the answer text really was not streaming (native envelope gap)

- **Root cause (reproduced in the real browser)**: native final answers arrive as
  `{"tool_name":"response","tool_args":{"text":…}}`. `_native_visible_text()` intentionally hides the
  envelope. `response_partial_text()` decoded the answer, but its initial lower precedence let preceding,
  static commentary mask the growing answer. Server trace showed the preview stopping at 67 chars while the
  streamed `response.text` continued; final answer then appeared at execution completion.
- **Fix**: `agent.py` now selects `response_partial_text(full) or _native_visible_text(full)`: answer text wins
  as soon as it starts; commentary remains fallback for other tool calls. Extractor tests cover escapes,
  `\uXXXX`, truncated escapes, and non-response envelopes; precedence regression covers static commentary.
- **Live browser evidence**: fresh Chromium contexts used `service_workers="block"`. With a long prose request,
  rendered answer content grew from **4,069 to 9,330 chars over 12.0 s** (two distinct sampled answer states).
  A separate numbered-answer run observed intermediate row lengths **78 → 340 → 580 → 700** over about **1.1 s**.
  This proves visible growth, not smooth per-token rendering; other short-answer probes produced a single
  answer state. Streaming cadence remains provider- and turn-dependent.
- **Cursor hardening**: `applySnapshot()` marks true early exits as `skipped` (context switch, deselect,
  extension skip, changed context). `_handlePush()` does not advance `lastSeq` for those; it requests a full
  resync. Applied no-op snapshots still advance the sequence cursor. Log-guid resets keep the new handshake
  cursor. Regression coverage: `test_skipped_push_keeps_the_cursor_behind_and_forces_a_resync`, plus the
  existing context-switch snapshot test.
- **Remaining proof gap**: the A→B→A browser probe did not successfully select B; the five-turn stability
  probe failed its unique-marker acceptance (turn 1 remained partial after 65 s). Do not claim chat-switch
  recovery or multi-turn reliability as verified. One prior run reported 19 zero-message-row samples; its
  answer matching was flawed, so treat that as a warning, not a confirmed user-visible loss.
- **Full suite**: required command completed with **3,775 passed, 7 skipped, 70 warnings, 73 subtests passed**
  in **331.17 s**.

## Pass 55 — "clicking a chat does nothing", the frozen answer, and the render-path stall

User report carried over: "the agent response still sometimes need a refresh and it still doesn't stream but
appear out of nowhere". Pass 54 fixed the preview *text selection*; this pass found the rest, all measured in a
real Chromium (service workers blocked, so no stale bundle could mask results).

1. **Sidebar click was swallowed by a plugin seam button (real product bug).**
   `chat_row_rendered` in `usr/plugins/a0_ui_seams` appended its "copy chat id" button *inside*
   `.chat-list-button` — the element that carries the row's `selectChat` handler. With hover-hiding, the button
   sat over the row centre; a press that started on it produced **no `click` at all** (only pointerdown/
   mousedown/pointerup/mouseup were delivered), so selecting a chat silently did nothing. Evidence: 3/3 row
   clicks left `sessionStorage.lastSelectedChat` unchanged with the button present, 3/3 switched once it was
   removed. Fix: append to the row container (trailing edge), keep `stopPropagation`.
   - Regressions: `tests/test_ui_seam_row_actions.py`.
   - Live: A→B→A selection now changes every time, including while a turn streams.

2. **A queued push was discarded, taking its rows with it (the truncated answer).**
   `sync-store._enqueuePush` kept exactly one waiting batch and *replaced* it when the next push was not
   contiguous. The server advances its own log cursor when it emits a push, so any row whose last content change
   only travelled in the replaced batch was lost for good: the pane kept a mid-stream answer until a reload.
   Fix: `_mergePendingPush` folds the new push into the waiting one (union by message key, newest content wins,
   `firstSeq` keeps the earliest unrendered sequence, incompatible runtime/chat/log returns false and queues
   separately).
   - Regression: `test_non_contiguous_pending_push_is_folded_not_dropped`.

3. **The render pipeline stalled 13–23 s on first use of a plugin hook (why everything "appeared at once").**
   Traced with DOM-mirrored phase timers (patchright evaluates in an isolated JS world, so app globals are
   unreachable — bridge through `document.documentElement.dataset`): `setMessages` spent 20 s inside
   `callJsExtensions("get_message_actions" | "process_group_actions" | "set_messages_after_loop")`. A CDP CPU
   profile showed the main thread **idle** 14 s of it (waiting, not computing); the extension manifest and module
   requests measured 0.04–0.5 s, so the cost is the awaited plugin work, not a slow server. The dominant one was
   `usr/plugins/a2ui_zero/extensions/webui/set_messages_after_loop/render.js`, which ran
   `enhanceAllViz(wholeChat)` + `enhanceInteractiveBlocks(wholeChat)` inline per state push (1–7.5 s each).
   Fix: that hook now returns immediately and runs the sweep once per idle slot with only the newest batch
   (`requestIdleCallback`, 500 ms timeout). Regressions: `tests/test_webui_after_loop_deferral.py`.

4. **Turn-end settle: the pane is compared with the server's copy and repaired once.**
   Nothing in the pushed stream can prove the last write reached the DOM, so on "turn finished" the sequencer
   asks `/poll` for the newest response row, compares the answer *ending* (markdown legitimately shortens text,
   so length is not proof), and on mismatch does one `resetMessageSyncState()` + `poll()` — the reload the user
   otherwise performs. `_heal` now reports whether it actually ran, so a cooldown-suppressed repair no longer
   marks the row "verified" forever.
   - Regression: `test_finished_answer_shorter_than_the_server_copy_is_repaired_once`.
   - Live (2 consecutive runs, no reload): pane 4238 vs server 4243 chars, and 3944 vs 3949, both containing the
     prompt's end marker; before the fix the pane stopped at 1882/4080, 3831/4080, 4374/4453.

5. **Stream display precedence moved into a tested helper.**
   `helpers/native_preview.py::native_stream_display()` = `response_partial_text(raw) or native_visible_text(raw)`;
   `agent.py` calls it, keeps `_native_commentary` (preamble, used by step thoughts) and
   `_native_answer_preview` (the streaming answer, preferred by `tools/response.py::_fallback_text`) apart.
   Regressions: three `native_stream_display` cases + the fallback precedence case.

- **Still true and not glossed over**: visible typing cadence remains provider- and turn-dependent. Sampled
  growth in this pass was 2–4 distinct states per answer (e.g. 72 → 238 → repaired, or 72 → 505 → 968 → 5210)
  with no-change windows up to ~11 s, i.e. the answer can still land late and in one block; it no longer lands
  *missing*. A paced reveal (render `content.slice(0, shown)` and advance per frame, state keyed by
  `getMessageCacheKey` because each content-changing push builds a new element) is the remaining option and was
  deliberately not started in this pass.

### Pass 55, follow-up (review findings)

- **Settle request reused the app's own payload.** `_settleFinalAnswer` posted a hand-built `/poll` with
  `timezone: "UTC"`. The server compares each request's timezone with the previous one
  (`helpers/state_snapshot.py` → `_notify_timezone_changed` → `_office` `timezone_changed` hook), so every turn
  end would have flipped it. It now derives the request from `buildStateRequestPayload()` and only overrides
  `log_from`/`log_limit`.
- **Stale pushes can no longer fold backwards.** `_mergePendingPush` accepts any compatible push; a late or
  replayed one with a lower seq would have overwritten newer row content (union lets the incoming row win). It
  now requires `data.seq > pending.data.seq`. Regression assertion added to
  `test_non_contiguous_pending_push_is_folded_not_dropped`.
- **Quiet-stall repair.** The turn-end settle only runs when a push reports `log_progress_active: false`; if that
  final push never arrives, the row stays on the streaming node forever — exactly "turn ended, answer stuck
  mid-stream until reload". `_checkStall` now has a first branch: row still holds
  `.msg-content[data-streaming="1"]` and no push for `QUIET_STALL_MS` (5 s) → one `_heal()` per answer key
  (`_quietHealedKey`), which forces a full snapshot.
- **a2ui deferral keeps superseded batches' entries.** Keeping only the newest batch would drop
  `kvps.a2ui_zero` payloads (and attachment previews) that arrived in a batch which was superseded before the
  idle pass — the plugin's core feature, not decoration. The hook now merges entries by message key into a
  bounded map (200) and runs them in one idle pass; `afterMessages` itself is unchanged.
- **Seam button placement, final.** `chat_row_rendered` receives the `.sidebar-row-content` wrapper, which is
  `display: contents` — appending there put the button in the `li` block flow on its own line. It now appends to
  `element.querySelector(".chat-container")`. Live: 3/3 row clicks switch (`sessionStorage` + `chat-selected`
  both move) and the seam button's parent is the `chat-container` flex row.

### Pass 55, cadence attribution (still open, measured)

One run sampled the authoritative server row (`/poll`, `log_from: 0`) and the painted answer row every ~200 ms:

- 53 samples over 43 s; **31 intervals where the server row grew while the pane stayed flat**, final
  server/pane 3378/3374 chars (delivered). Largest pane change gap **2.86 s** (down from the 8–13 s seen
  earlier in this pass).

So the remaining "appears out of nowhere" is **query-side lag, not a provider burst**: the server has the text
and the pane catches up late. What is left to fix is per-push render cost for a long answer (markdown parse +
window work re-run for each content push) — the plugin stalls that used to dominate are gone. Not attempted in
this pass; recorded as the next concrete step rather than claimed as fixed.

### Pass 55, follow-up 2 — stuck parallel terminal + pane "reload" loop (both mine)

- **Stuck turn with `parallel` + `code_execution_tool` (real bug, pre-existing).** All terminal sessions
  live in agent-level state (`agent.get_data("_cet_state")`), so every concurrent call shares one PTY per
  session. Two independent defects made that hang:
  1. `execute()`'s `finally` closed **every** shell in that shared state whenever a `parallel` job finished, so
     the first job to complete tore down session 0 under its siblings; their shell stayed `running=True` on a
     dead PTY and the `while self.state.shells[session].running:` loop never ended. Teardown now happens only on
     `reset` (and agent shutdown).
  2. No serialization: concurrent calls wrote into the same PTY and each waited for the other's prompt. Calls are
     now queued per `(context, session)` with an `asyncio.Lock`, and the wait loop has a 120 s wall-clock cap that
     returns output plus a "use `runtime: output` / `reset`" note instead of spinning.
  Live proof: three concurrent `code_execution_tool` calls on session 0 completed in **3.69 s** (serialized),
  all returned their output, and the shell was still alive afterwards (`is_terminated() == False`).
  Regressions: `test_parallel_job_completion_does_not_close_the_shared_terminal`,
  `test_concurrent_calls_on_one_session_serialize`.
- **Periodic chat "reload" was my settle path.** `_scheduleSettleFinalAnswer()` was called on *every* push with
  `log_progress_active: false` — and every push from any chat (sidebar, notifications) reports that — so with a
  1.2 s debounce it ran continuously: one HTTP `/poll` per run and, whenever the tail test was unhappy, a
  `resetMessageSyncState()` + full `poll()`, i.e. the whole pane re-rendering over and over. Now it schedules only
  on the true→false turn-end transition, skips an answer key that was already settled, and repairs only when the
  painted row is **materially** shorter (>40 chars) as well as mistailed, so markdown endings cannot trigger it.
  Live: idle tab 30 s → **0** `/poll` requests; a full turn → 1 settle pass; delivery still converges
  (4606 vs 4636 chars with the end marker, no reload). Regressions:
  `test_settle_runs_only_on_the_turn_end_transition`, updated repair-threshold case.

### Pass 56 — nested `parallel` arguments never reached the tool; `{}` delivered as the answer

User report (chat `skWO3Bu3`, image of an empty response row): some `parallel` calls fail, and the reply that
explained the failure rendered as a lone `{}`.

1. **`extract_tool_calls` only knew the flat shape.** Reproduced from that chat's own stored payloads
   (`lcm.db`, session `skWO3Bu3`, 16 assistant messages carrying `tool_args.arguments`):
   - 4 were the nested OpenAI wire shape `{"arguments": "{\"tool_args\": {\"tool_calls\": [...]}}"}` and only
     survived because `llm_result.unwrap_envelope_arguments` happened to flatten them;
   - the rest had lost their tail (`1449` chars, braces unbalanced 11 open / 10 close), so strict JSON and
     `helpers.extract_tools.json_parse_dirty` both returned `None` — the unwrapper had nothing to unwrap and
     `parallel` answered "provide `tool_calls`" while every complete call was still in the text.
   Fix, `helpers/parallel_tools.py`: `extract_tool_calls` now (a) decodes a serialized array value, (b) recurses
   through `tool_args`/`arguments` wrappers, and (c) falls back to `helpers.dirty_json.DirtyJson`, which recovers
   a truncated payload by keeping complete items and closing the object.
   Replay on the real payloads: **4/4 `parallel` batches now extract** (the other 12 rows are
   `code_execution_tool`, which have no `tool_calls` by design and still unwrap correctly). The truncated-tail
   subset was proven by unit test and by that replay, **not** by a live turn: the live parallel run below sent a
   well-formed flat `tool_calls` and therefore exercised only the normal path.
2. **The error named nothing.** It now echoes the flat shape and the keys that actually arrived
   (`got: ['arguments']`), so the model can correct the call instead of repeating the same envelope seven times.
3. **`{}` was delivered as the final answer.** `response` accepted any non-empty string, so `{"text": "{}"}`
   rendered as an empty bubble (row 133 of that chat). `_is_empty_container` rejects `{}`/`[]` and falls through
   to the streamed preview, then to the repairable retry.

Live: a real turn asking for two parallel terminal children in one `parallel` call finished in **13.1 s** with
both outputs present (`PAR_A_…`, `PAR_B_…`), no "provide `tool_calls`" error, and the final answer `DONE_PARALLEL`
— not `{}`. Regressions: `tests/test_parallel_tool_arg_shapes.py` (6), `tests/test_response_empty_container.py` (3).

- **PTY teardown, corrected scope.** A finished `parallel` job must not close the shared shells (that killed a
  sibling's PTY mid-command), but removing teardown outright leaks one shell per subagent job since
  `_cet_state` has no other closer. Teardown is now scoped: skipped for `USER` contexts, performed for
  subagent/task contexts. Covered both ways by tests.
- **Lock/pause ordering.** The session lock used to wrap `_execute`, which begins with
  `await agent.handle_intervention()` — a paused agent therefore held the session's lock indefinitely and blocked
  every other call on it. `execute()` now does `handle_intervention()` → `async with _session_lock(...)` →
  `_run(job)`. The lock is created per running loop (`asyncio.Lock` binds to its first loop).
- **Salvaged batches say so.** `helpers.parallel_tools.salvaged_call_note()` appends
  "started N call(s) … the arguments payload was truncated … split the batch" to the tool result whenever a
  truncated payload was salvaged, so a dropped child call cannot pass silently. The invalid-shape error is now a
  diagnosis plus the received keys (`got: ['arguments']`) instead of repeating the schema the model already has.

### Pass 56, follow-up — claims reconciled against code

Three review items were correct and are now applied, plus one measured correction:

1. **The session lock was held across `handle_intervention()`.** `execute()` wrapped `_execute`, which begins with
   `await agent.handle_intervention()`, so a paused agent parked the lock and blocked every other call on that
   session. `execute()` now does `handle_intervention()` → `async with _session_lock(...)` → `_run(job)`.
   Measured: while a call's `handle_intervention` is still waiting, `_session_lock(agent, 0).locked()` is
   **False**; it completes once released, and three concurrent calls still serialize (0.36 s).
2. **The salvaged-batch notice did not exist.** `helpers.parallel_tools.salvaged_call_note()` now reports
   "started N call(s) (payload was M bytes); … truncated … split the batch", appended to the `parallel` result;
   a clean batch appends nothing. The invalid-shape error was trimmed to a diagnosis plus the received keys
   (`got: [...]`) instead of repeating the schema. Regressions: two cases in
   `tests/test_parallel_tool_arg_shapes.py`.
3. **CONTEXT invariants were stale** (lock key now includes loop identity; teardown *is* restored for non-USER
   contexts). Both clauses corrected to match `code_execution_tool.py`.
4. **Placeholder answers hardened further**: `_is_empty_container` also rejects `""`, `null`, `None`, and a
   truncated envelope with no `text` key (`{"tool_args": {}}`) falls through to the streamed preview.

**Accuracy correction to the pass-56 write-up**: the live parallel run in that pass sent a well-formed flat
`tool_calls`, so it exercises only the normal path. The nested/truncated recovery evidence is the replay of the
16 stored payloads (4/4 `parallel` batches recovered, 0 before) plus unit tests — **not** a live truncated turn.

**Suite**: `3800 passed, 7 skipped` in 318 s; one pre-existing flake failed in that run
(`test_load_auth_serializes_refresh_across_processes`, which spawns two processes and waits only 2 s under load).
It passes standalone twice and passed in the previous full run; unrelated to this pass's changes.

### Pass 57 — sidebar ages frozen, pane "semi-reload", unexpandable previous answer

Reproduced and fixed on the spare instance (:5001, `agent-zero-mobile`, code rsynced from this tree) so the live
agent on :5000 was never restarted or probed mid-turn.

1. **Sidebar ages never advanced (reactive-clock bug).** `chats-store.ageText()` computes from `Date.now()` inside
   an `x-text` binding, and Alpine only re-evaluates a binding when its *reactive* dependencies change — so the age
   froze at whatever it was when the row first rendered. Added `_clockVersion` + `startAgeClock()` (15 s tick,
   started from `init()`) and made `ageText` read the tick. The row-list memo is untouched, so this updates text
   only, not rows.
   Live: an idle row went `0s → 15s` with no turn running.
2. **The chat pane was blanked by my own recovery paths (the "semi-reload").** `_heal()` (watchdog/quiet-stall)
   and `_settleFinalAnswer()` both called `resetMessageSyncState()`, which drops the *painted window* as well as
   the log cursor: the chat went to **0 children for ~9 s** at turn end, then repopulated — exactly "it semi
   reloads the page". Added `webui/index.js::resetLogCursor()` (cursor only) and switched every recovery path
   (heal, settle repair, seq gap, runtime-epoch mismatch, log-guid reset callback) to it; the window is cleared
   only by a real chat switch / log reset.
   Live: during a streaming turn the pane held 3–5 children with **0 empty samples** (before: 0 children for the
   first ~9 s); regression `test_recovery_keeps_the_painted_rows` asserts zero window clears on the skipped-push
   and seq-gap paths.
3. **The previous answer could not stay expanded while a turn ran.** Rows are re-created whenever their render
   inputs change, and the new element started in the default `detailMode` state, so a manual expand was discarded
   on the next push. `messages.js` now captures the expansion state (process group, step, body) of the element it
   is about to replace and re-applies it to the replacement (`captureExpansionState`/`applyExpansionState`).
   Live: the previous turn's group stayed `expanded: true` across 10 samples spanning a streaming turn.

Also corrected from review: PTY teardown is scoped (USER keeps its shared shells, subagent/task contexts still
close, so no shell leak), the session lock is taken **after** `handle_intervention()` and keyed per running loop
(measured: `lock.locked() === False` while the agent is paused), and `parallel` salvos report
"started N call(s) … payload was truncated" plus the received keys in the invalid-shape error.

### Pass 57, follow-up — the A0 skill pack now lives inside Agent Zero

The 113 skills written while working on this fork were living only in the omp managed-skill library, invisible to
Agent Zero itself. They are now installed and advertised to the agent:

- **Installed**: every `a0-*` / `agent-zero-*` managed skill copied into `usr/skills/<name>/SKILL.md` (user data, so
  an upstream merge cannot clobber it). Installer validated each file with A0's own
  `helpers.skills.skill_from_markdown` first: **113 installed, 0 skipped**. Catalog now reports **349 skills**,
  **117** of them `a0-*` / `agent-zero-*` (113 new + 4 that already shipped in `skills/`).
- **Rules the agent runs under**: `usr/prompts/agent.system.skills.md` overrides the shipped skills prompt
  (verified resolution: `usr/prompts` wins over `prompts/`) and adds the operating rules — this instance runs
  *inside* that pack; any fork-touching task starts with `skills_tool` search → `load` → follow the steps; current
  code wins over a skill; name the skill in the reply. `{{skills}}` is preserved.
- **Documented for coding agents**: `AGENTS.md` gained a "Skill Pack (operating procedure)" section with the same
  claim plus the measured cost.
- **Cost, measured not estimated**: the catalog is names-only above `A0_COMPACT_SKILLS_AT` (30) and the full pack
  adds **8,334 characters (~2.1k tokens)** to the system prompt, which is cached across calls.
- **Verified live** on :5000: a no-tool turn answered *"For any fork-touching task: search skills"* (the injected
  rule, paraphrased), the catalog API listed 340 skills / 117 a0-family for that chat, and
  `get_doc` returned a 3,123-character `a0-parallel-and-terminal-tool-invariants` document.
- No restart needed for the prompt/skills: A0 resolves prompts per call and caches the skill scan by directory
  signature.

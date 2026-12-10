# destination_files.py DOX

## Purpose

- Own the `destination_files.py` helper module.
- This module performs bounded file reads and writes in whichever filesystem an agent tool selected: the local workdir, a sandbox guest, or a connected host.
- Keep this file-level DOX profile synchronized with `destination_files.py` because this directory is intentionally flat.

## Ownership

- `destination_files.py` owns the runtime implementation.
- `destination_files.py.dox.md` owns durable notes about responsibilities, contracts, side effects, and verification for that implementation.
- Top-level functions:
  - `resolve(agent, destination: str = "local") -> ExecutionDestination`
  - `read(agent, destination: str, path: str, *, limit: int) -> bytes`
  - `write(agent, destination: str, path: str, content: bytes, *, limit: int, expected: str | None = None) -> str`
  - `_sandbox_command(agent, sandbox, operation, path, limit, expected, payload)`
  - `_host_file(agent, path, *, write=False)`
- Notable constant: `_GUEST_FILE` — the guest-side Python program executed inside the sandbox.

## Runtime Contracts

- Helper modules own reusable framework APIs and must preserve public callers unless all callers, tests, and docs are updated together.
- Every read and write is **bounded**: content larger than `limit` raises `ValueError` rather than truncating silently, and the guard is enforced on both sides of the transfer (host-side length check, guest-side `read(limit + 1)`).
- Non-regular files are refused (`Expected a regular file`). The guest checks `S_ISREG` both by path stat and by `fstat` on the opened descriptor, so a symlink or FIFO swapped in after the path check cannot be streamed.
- `resolve` maps `"local"`, `"host"`, or a sandbox destination through `plugins._code_execution.helpers.destinations`. `"host"` short-circuits to an `ExecutionDestination` without resolving a sandbox.
- Sandbox execution goes through `plugins._sandboxing.helpers.runtime` (`get_manager`, `ensure_running`, `process_command`). Service sandboxes are refused with `PermissionError` — they are not agent file destinations.
- The sandbox subprocess is bounded in three independent ways: a `limit`-derived stdout ceiling, a 30 s monotonic deadline enforced through `select.select`, and termination (then kill) of the child on any `BaseException`. Output past the ceiling raises `ValueError`.
- Writes are staged and swapped, never written in place: a `NamedTemporaryFile` in the destination directory, `flush` + `fsync`, optional mode preservation, then `os.link` for a new file or `os.replace` for an existing one. The staged file is unlinked in a `finally`.
- `expected` is a SHA-256 guard for read-modify-write. The guest re-reads the file and compares before the swap, and an existing target is additionally checked on `(st_dev, st_ino, st_mtime_ns, st_size)` so a file that changed during the write raises `File changed during write`.
- Host transfers go through the `_a0_connector` file browser: the path is resolved relative to the connection's `root_path` and rejected when it escapes (`..`, drive prefix) — containment is lexical on the *host's* platform (`ntpath` vs `posixpath`), and the connection must have the matching `upload`/`download` permission.
- Local reads apply `files.fix_dev_path` before opening, so a logical `/a0/...` path resolves to the real checkout.

## Cross-Module Contracts

- `plugins/_code_execution/helpers/destinations.py` owns destination identity (`ExecutionDestination`, `resolve_code_execution_destination`); this module only consumes it.
- `plugins/_sandboxing/helpers/runtime.py` owns sandbox lifecycle and command construction (`process_command(..., agent_only=True)`).
- `plugins/_a0_connector/helpers/file_browser.py` owns `HostFiles`/`Provider`; `remote_tool_sids_for_context` decides which connections may serve this context.
- `plugins/_code_execution/tools/code_execution_tool.py` and the text-editor tool are the callers that pass `destination`, `limit`, and `expected`.

## Key Concepts

- "Destination" is a first-class concept: the same logical path means a different filesystem per destination, so containment must be evaluated against that destination's root, not the framework root.
- Staging plus `os.replace`/`os.link` gives atomicity; the `expected` digest plus the stat tuple gives optimistic concurrency, which is what makes a read-then-write tool safe against a concurrently edited file.
- The guest program is passed inline via `python3 -I -c`, so it must stay self-contained (stdlib only) and must not import framework modules.

## Work Guidance

- Preserve public helper APIs used by core code and plugins unless every caller is updated.
- Keep path, auth, secret, persistence, network, and subprocess behavior explicit and bounded.
- Any new destination kind must define its own containment rule and its own bound enforcement; never fall through to an unbounded read.

## Verification

- Run targeted tests for changed helper behavior; run security regressions whenever path containment or subprocess handling changes.
- `tests/test_destination_files.py` is the owning test: it covers connected-host binary transfer with independent upload/download grants, sandbox patch scoping with stale-content rejection, browser upload from the selected filesystem, and indexing the selected bytes.
- `tests/test_browser_tool_output.py` drives the read/write seam through mocks.
- `tests/test_dev_path_resolution.py` covers the local `/a0` logical-path resolution this module relies on.
- `tests/test_sandbox_storage.py`, `tests/test_sandbox_shell.py`, and `tests/test_integration_sandbox_boundaries.py` cover the sandbox runtime and boundary behaviour this module delegates to.
- Verify file-level documentation coverage with a shell loop that checks every `helpers/*.py` has a matching `helpers/*.py.dox.md`.

## Child DOX Index

No child DOX files.

# blocking.py DOX

## Purpose

- Own the bounded worker-thread offload used by async tools that must call a synchronous, genuinely blocking API.
- The agent process runs every chat, stream, tool turn and background task on one event loop; a blocking call inside an async tool stalls all of them.

## Ownership

- `blocking.py` owns the runtime implementation; `blocking.py.dox.md` owns the durable contract.
- Public API: `run_blocking(func, *args, limit=DEFAULT_MAX_CONCURRENCY, **kwargs) -> Any` (async).
- `DEFAULT_MAX_CONCURRENCY = 4`.

## Contracts

- Opt-in only. Callers decide per call site; nothing is offloaded implicitly, so default tool semantics, ordering and concurrency stay unchanged.
- Concurrency is bounded per running event loop by a cached `asyncio.Semaphore`, independent of the default executor size.
- The callable runs with `asyncio.to_thread`; return values and exceptions propagate unchanged so callers keep their existing error handling.
- Work must be independent of agent loop state (no `agent`, history, log or intervention access inside the offloaded callable).
- Current callers: `plugins/_office/helpers/libreoffice.py` async wrappers (`avalidate_docx`, `avalidate_odf`, `aconvert_document`), used by `plugins/_office/tools/office_artifact.py` and `plugins/_office/api/office_session.py`, because LibreOffice runs as a blocking subprocess for up to `CONVERT_TIMEOUT_SECONDS`.

## Verification

- `tests/test_blocking_offload.py` proves loop responsiveness, error propagation, the concurrency bound, and that the office wrappers call the blocking implementation.

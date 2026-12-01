# tool_runtime.py DOX

## Purpose

- Own the tool-execution seam and the explicit per-invocation concurrency metadata used by the batch scheduler.

## Ownership

- `ToolRuntime.execute` is the indirection point; the default `HostToolRuntime` keeps existing in-process execution. A future process/Docker adapter can replace it without changing tool names or plugin tool implementations.
- `capabilities(tool, **args)` reads `concurrency_safe_for(**args)` when the tool defines it, else the class attribute `concurrency_safe`, and reports `{"concurrency_safe": bool, "isolation": "host"}`.
- `can_run_concurrently(tool, **args)` is the boolean projection used by `Agent` before dispatching a batch.
- Module-level singleton: `runtime: ToolRuntime = HostToolRuntime()`.

## Contracts

- Unknown tools serialize: anything that does not explicitly opt in returns `concurrency_safe False`.
- Opting in is a statement that the invocation is independent, stateless, and does not mutate agent/history/intervention state. `helpers/tool.Tool.concurrency_safe` / `concurrency_safe_for` are the declaration points.
- Read-only metadata: nothing here mutates tools, agents, or job state.

## Verification

- `tests/test_parallel_scheduler.py` and `tests/test_tool_runtime.py` cover capability reporting and batch selection.

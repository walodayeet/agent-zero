# task_runtime.py DOX

## Purpose

- Own the per-context async task registry behind the `task` tool, `code_execution_tool(wait: false)` and `call_subordinate(wait: false)`.
- Provide start/status/logs/await/collect/cancel/list semantics on top of the shared parallel job store.

## Ownership

- `task_runtime.py` owns the runtime implementation; `task_runtime.py.dox.md` owns the durable contract.
- Task ids use the `task-<8 hex>` prefix, are stable and never reused.
- Reuses `helpers.parallel_tools` rather than adding a second scheduler: same per-`AgentContext` store, same `ParallelJob` records, same deferred-task plumbing, so `parallel` and `task` always observe one consistent job set.

## Contracts

- Two job kinds:
  - **deferred** jobs (subordinates, generic tools, `code_execution_tool` worker runs) execute on the shared background event loop through `DeferredTask`.
  - **cooperative** jobs (terminal sessions) carry a `poller` coroutine because the PTY reader belongs to the loop that created the shell; their progress is driven by `refresh_parallel_jobs` rather than the background loop.
- `await` never kills anything: a timeout returns a live snapshot with `wait_timed_out`.
- `await`/`collect` deliver each finished task exactly once and then remove it from the store; collecting is the only consumer of `result`/`result_path`.
- Results longer than `OFFLOAD_THRESHOLD` (16k chars) are persisted to `usr/tool-results/<task_id>.txt`; the model sees `PREVIEW_CHARS` (4k) plus the path. `ensure_offload` runs before any read so an oversized result is never inlined by accident.
- `finish_task` records the terminal state through `_finish_job`, then offloads, so state, preview and result file agree.
- `register_task` attaches parent history promotion (`parent_history`) so a subagent's messages can be replayed into the parent exactly once at collection time.
- Context removal cancels registered work (`agent.AgentContext.remove` → `cancel_context_tasks_sync`); nothing keeps running without an owning context.
- Completion visibility is passive: `refresh_parallel_jobs` announces each finished job once in the context log (`ParallelJob.announced`) and `build_parallel_jobs_extras` surfaces finished jobs on the next normal prompt build. No auto-wake model turn, no polling loop.
- `wait: false` inside a `parallel` job is rejected because a job-owned shell belongs to the parallel worker; callers must use the `task` tool instead.

## Side effects

- Writes result files under `usr/tool-results/`, mutates the per-context job store, and closes background worker contexts on cancel/collect.

## Verification

- `tests/test_task_runtime.py`, `tests/test_task_completion_notices.py`, `tests/test_code_execution_async.py`, `tests/test_call_subordinate_async.py`, `tests/test_parallel_scheduler.py`.
- Live check: `task start` returns an id immediately, `collect` returns the output once, and cancellation leaves no running worker.

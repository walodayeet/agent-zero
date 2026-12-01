# Plan 004: Introduce a tool runtime seam and safe parallel native calls

> This plan was revised after plugin-safety audit. Parallel calls are supported, but default tool eligibility is fail-closed.

## Implementation
- `helpers/tool_runtime.py`: `ToolRuntime`/`HostToolRuntime`, explicit `Tool.concurrency_safe = False` default.
- `agent.py`: native multiple `function_calls` use the batch path only when every resolved tool class explicitly opts in; otherwise calls are sequential in model order. `response`, `scheduler`, and `code_execution_tool` are always sequential unless an explicit `A0_SEQUENTIAL_TOOLS` override changes only the extra tool list; hard-coded behavior remains for `response`/`scheduler`.
- Batch path runs before hooks sequentially, executes opted-in tools concurrently, commits after hooks/history in model order. `InterventionException` cancels siblings and skips commits. Task-local `current_tool` uses `ContextVar`.
- Tool capability is per-invocation: `Tool.concurrency_safe_for(**args)` defaults to explicit class metadata. Audited opt-ins: `a0_evey_verification` probes (`verify_url`, `verify_repo`, `verify_endpoint`, `verify_dns`) and `SkillsTool` actions `list`/`search`; `load`/`read_file` stay sequential. `SearchEngine` remains serialized because its execute path calls `handle_intervention`. Unknown/plugin/MCP tools remain sequential.
- `agent_parallel_tools` defaults true; actual concurrent execution happens only for explicit safe invocations. `A0_MAX_PARALLEL_TOOLS` / setting caps opted-in concurrency.

## Compatibility evidence
- Bundled + installed plugin scan found only five `current_tool` references, all in `tool_execute_after`/time-travel; ordered after-hook commits preserve their selection context.
- Existing tool names, API, plugin routes, and `chat.json` unchanged.
- Tests in `tests/test_tool_parallel.py` cover overlap for explicitly opted-in fixtures, ordered hook/history commits, intervention cancellation, and sequential break-loop tools. Unknown tools test fail-closed in `tests/test_tool_runtime.py`.

## Explicit limitations
- Runtime call to `_resolve_tool_for_call` happens before entering the batch, then sequential fallback re-resolves on failure; a dynamic tool registry change between these steps remains serialized rather than parallel.
- Parallelism does not assume external CLIProxy/Hermes/Herdr processes. Herdr may be used as its own background job manager, but it is not part of A0's tool execution contract.
- Marketplace plugins remain serialized unless the class opts in. This is intentional safety, not a claim that arbitrary marketplace tools are parallel-safe.

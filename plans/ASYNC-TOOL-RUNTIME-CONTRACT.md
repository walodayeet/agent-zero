# Async Tool Runtime Contract (research/implementation)

Goal: keep all prompts, plugins, and tools, while allowing long terminal/subagent work to continue without blocking the main agent.

## Public tool
Name: `task` (minimal prompt; exact name may change only with tests)
Actions:
- `start` — `tool_name`, `tool_args` -> `{status:"started", task_id, tool_name}`
- `status` — `task_id` -> state, elapsed, preview, exit/error
- `logs` — `task_id`, optional `tail` -> output tail or result handle
- `await` — `task_id|task_ids`, `timeout` -> result/preview; must not kill on timeout
- `collect` — `task_id|task_ids` -> removes completed tasks and returns results
- `cancel` — `task_id|task_ids` -> cancels process/subagent
- `list` — active and completed tasks for current context

## Store
- Per `AgentContext` data key, not global.
- Task record: id, tool_name, state(pending/running/success/error/cancelled/timeout), created/started/completed, args, preview, result_path, error, context_id/child id.
- IDs: `task-<8 hex>`; stable; no reuse.

## Terminal
`code_execution_tool(wait:false)`:
- start command in a persistent session; return task_id immediately.
- `status/logs/await` read session output; `cancel` kills process/session.
- `wait:true` keeps current behavior.
- No orphan process at context removal; cancel.
- Preview limited; full output in result file.

## Subagent
`call_subordinate(wait:false)`:
- creates/reuses child, starts `run_subordinate` in background, returns task_id/context_id.
- parent can continue; `task steer` sends message to child (if implemented), `task await/collect` returns result, `cancel` stops.
- child result saved to parent history only on collect/await, once.

## Result offload
- >16k chars: write full result to `usr/tool-results/<task_id>.txt`; return preview + path/id.
- No raw multi-MB outputs in model context.

## Parallel/dependency
- `parallel` remains the portable path (works with text protocol).
- Optional `depends_on` per call; independent calls concurrent, dependent serial.
- Native parallel is provider-gated; do not claim it on text/DeepSeek route.

## Safety
- No auto-background for side-effectful tools; opt-in metadata.
- Plugin tools default sync.
- Tool policy applies to task start and execution.
- Cancel on context remove; timeout does not silently kill.
- Do not modify live service or commit/push.

## Tests
- unit: task lifecycle start/status/await/cancel/collect; timeout doesn't kill; context isolation.
- integration: terminal `wait:false`; subagent `wait:false`; parallel dependency.
- no prompt file changes unless adding the minimal task tool doc.

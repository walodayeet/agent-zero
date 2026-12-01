### task
run slow tool work in the background and collect it later instead of blocking this turn.
args: `action` (`start|status|logs|await|collect|cancel|list`), `tool_name`, `tool_args`, `task_id` or `task_ids`, `timeout`, `tail`.
- `start` with `tool_name` and `tool_args` and continue working. `code_execution_tool` (terminal/python/nodejs) keeps its own session state and runs with `wait: false`; other tools run in an isolated background worker.
- `await` waits up to `timeout` seconds (default 300), returns each finished task once, and never kills anything: on timeout it returns a live snapshot to await again.
- `collect` returns finished tasks without waiting; `cancel` stops the command or session.
- `status`/`logs` show live progress (`logs` with optional `tail` lines); `list` shows the current chat's tasks.
- long output is written to a result file; the response then holds only a `preview` and `result_path`.
- use only for work you do not need right now; run dependent steps sequentially.

Start a background terminal command and collect it later:
~~~json
{"tool_name": "task", "tool_args": {"action": "start", "tool_name": "code_execution_tool", "tool_args": {"runtime": "terminal", "session": 0, "code": "pytest -q"}}}
~~~
~~~json
{"tool_name": "task", "tool_args": {"action": "await", "task_id": "task-1a2b3c4d", "timeout": 120}}
~~~

import json

from helpers import parallel_tools, task_runtime
from helpers.errors import RepairableException
from helpers.tool import Response, Tool
from helpers.tool_policy import ensure_tool_allowed


ACTIONS = (
    "start",
    "status",
    "logs",
    "await",
    "collect",
    "cancel",
    "list",
)

ACTIONS_HELP = ", ".join(ACTIONS)


class TaskTool(Tool):
    """Expose the per-context async task registry as a single tool.

    The registry itself lives in :mod:`helpers.task_runtime` and reuses the
    parallel job store, so `parallel` jobs and tasks started here are the same
    records.
    """

    async def execute(self, **kwargs) -> Response:
        args = {**self.args, **kwargs}
        action = str(args.get("action") or args.get("op") or "").strip().lower()
        if not action:
            action = "status" if self._raw_ids(args) else "list"

        try:
            message = await self._dispatch(action, args)
        except (ValueError, RepairableException) as exc:
            message = f"Error: {exc}"
        return Response(message=message, break_loop=False)

    async def _dispatch(self, action: str, args: dict) -> str:
        if action == "start":
            return await self._start(args)
        if action == "status":
            return task_runtime.format_tasks(
                await task_runtime.status_tasks(self.agent, self._require_ids(args))
            )
        if action == "logs":
            data = await task_runtime.logs_task(
                self.agent,
                self._single_id(args),
                tail=args.get("tail", task_runtime.LOGS_TAIL_LINES),
            )
            return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if action in {"await", "wait"}:
            return task_runtime.format_tasks(
                await task_runtime.await_tasks(
                    self.agent,
                    self._require_ids(args),
                    timeout=args.get("timeout"),
                )
            )
        if action in {"collect", "results"}:
            return task_runtime.format_tasks(
                await task_runtime.collect_tasks(self.agent, self._require_ids(args))
            )
        if action in {"cancel", "stop", "kill"}:
            return task_runtime.format_tasks(
                await task_runtime.cancel_tasks(self.agent, self._require_ids(args))
            )
        if action == "list":
            return task_runtime.format_tasks(await task_runtime.list_tasks(self.agent))

        raise ValueError(f"Unknown `action` {action!r}; use one of: {ACTIONS_HELP}.")

    async def _start(self, args: dict) -> str:
        tool_name = str(args.get("tool_name") or args.get("name") or "").strip()
        if not tool_name:
            raise ValueError("`start` requires `tool_name`.")
        if tool_name == self.name:
            raise ValueError("`task` cannot start itself.")
        if tool_name == "parallel" or tool_name in parallel_tools.DISALLOWED_PARALLEL_TOOLS:
            raise ValueError(f"`{tool_name}` cannot be backgrounded; call it sequentially.")

        tool_args = self._tool_args(args)
        ensure_tool_allowed(self.agent, tool_name)

        if tool_name in task_runtime.WAIT_AWARE_TOOLS:
            # These tools keep their own session/child state, so they must run in
            # this agent context with their native background support.
            message = await parallel_tools.execute_tool_call(
                self.agent, tool_name, {**tool_args, "wait": False}
            )
            return message

        calls = parallel_tools.normalize_parallel_tool_calls(
            [{"tool_name": tool_name, "tool_args": tool_args}]
        )
        jobs = await parallel_tools.start_parallel_jobs(
            self.agent, calls, id_prefix=task_runtime.TASK_ID_PREFIX
        )
        return task_runtime.format_started(jobs[0])

    def _tool_args(self, args: dict) -> dict:
        raw = args.get("tool_args", args.get("args"))
        if raw in (None, ""):
            return {}
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError("`tool_args` must be a JSON object.") from exc
        if not isinstance(raw, dict):
            raise ValueError("`tool_args` must be a JSON object.")
        return dict(raw)

    def _raw_ids(self, args: dict):
        return args.get("task_ids", args.get("task_id", args.get("ids")))

    def _require_ids(self, args: dict) -> list[str]:
        ids = task_runtime.normalize_task_ids(self._raw_ids(args))
        if not ids:
            raise ValueError("This `action` requires `task_id` or `task_ids`.")
        return ids

    def _single_id(self, args: dict) -> str:
        ids = self._require_ids(args)
        if len(ids) != 1:
            raise ValueError("`logs` requires exactly one `task_id`.")
        return ids[0]

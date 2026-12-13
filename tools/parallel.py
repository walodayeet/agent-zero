from helpers.tool import Tool, Response, coerce_bool
from helpers import parallel_tools
from helpers.strings import sanitize_string


class ParallelTool(Tool):
    async def before_execution(self, **kwargs):
        self.log = None

    async def after_execution(self, response: Response, **kwargs):
        text = sanitize_string(response.message.strip())
        self.agent.hist_add_tool_result(
            self.name,
            text,
            **(response.additional or {}),
        )
        await parallel_tools.collect_parallel_jobs(
            self.agent,
            getattr(self, "_collect_job_ids", []),
            promote_parent_history=True,
        )

    def _report_refusal(self, text: str) -> None:
        """Write a terminal row for a batch that was refused outright.

        `parallel` normally renders one row per CHILD (see
        `_log_parallel_child_started`), never a row of its own. So a batch that
        is rejected before any child starts -- e.g. `task` inside `parallel`, or a
        malformed payload -- produced NO row at all: the transcript showed
        "Using parallel" followed by nothing, and the reason lived only in a tool
        result the user cannot see. That is the "parallel tool calls that don't
        work" report.
        """
        try:
            from helpers.status_step import emit_step

            emit_step(
                self.agent.context,
                heading="parallel: batch refused",
                content=text,
                kvps={"status": "error"},
                type="info",
            )
        except Exception:
            pass

    def _report_skipped_children(self, skipped: list[tuple[int, str, str]]) -> None:
        """One row per skipped child, naming it and the reason.

        Silence here is the bug this replaces: `parallel` used to refuse the whole
        batch and render nothing, so a valid sibling silently never ran.
        """
        for index, tool_name, reason in skipped:
            try:
                from helpers.status_step import emit_step

                emit_step(
                    self.agent.context,
                    heading=f"parallel: skipped tool_calls[{index}] {tool_name}",
                    content=reason,
                    kvps={"status": "skipped", "index": index, "tool": tool_name},
                    type="info",
                )
            except Exception:
                pass

    @staticmethod
    def _skipped_note(skipped: list[tuple[int, str, str]]) -> str:
        if not skipped:
            return ""
        lines = "\n".join(
            f"- tool_calls[{i}] {name}: {reason}" for i, name, reason in skipped
        )
        return (
            "\n\nSkipped (did NOT run — call these separately, not inside `parallel`):\n"
            + lines
        )

    async def execute(self, **kwargs) -> Response:
        self._collect_job_ids = []
        args = {**self.args, **kwargs}
        action = str(args.get("action") or "").strip().lower()

        try:
            timeout = parallel_tools.coerce_timeout(args.get("timeout"))
            job_ids = parallel_tools.normalize_job_ids(args.get("job_ids"))

            if action == "cancel":
                results = await parallel_tools.cancel_parallel_jobs(self.agent, job_ids)
                return Response(
                    message=parallel_tools.format_parallel_results(results),
                    break_loop=False,
                )

            raw_calls, recovery_bytes = parallel_tools.extract_tool_calls(args)
            started_jobs = []
            skipped: list[tuple[int, str, str]] = []
            if raw_calls is not None:
                # Partial acceptance: one unrunnable child must not discard its
                # valid siblings. Every skip is reported below, because a model
                # that thinks it scheduled work which never ran is worse off than
                # one that got a hard error.
                calls = parallel_tools.normalize_parallel_tool_calls(
                    raw_calls, skip_disallowed=skipped
                )
                if skipped:
                    self._report_skipped_children(skipped)
                started_jobs = await parallel_tools.start_parallel_jobs(self.agent, calls)

            started_count = sum(job.state != "error" for job in started_jobs)
            started_job_ids = [job.id for job in started_jobs]
            all_job_ids = [*job_ids, *started_job_ids]

            if not all_job_ids:
                if skipped:
                    # Every child was unrunnable. Name them instead of claiming no
                    # payload arrived -- the payload was fine, the children were not.
                    refusal = (
                        "Error: no child in `tool_calls` could run inside `parallel`."
                        + parallel_tools.salvaged_call_note(recovery_bytes, 0)
                        + self._skipped_note(skipped)
                    )
                    self._report_refusal(refusal)
                    return Response(message=refusal, break_loop=False)
                # Echo what actually arrived: a provider that nested the calls one
                # level deeper (or truncated the payload) repeated the same shape
                # across seven calls because the error never named the problem.
                refusal = (
                    "Error: no callable payload reached this call "
                    f"({parallel_tools.tool_call_arg_hint(args)}). `parallel` needs a "
                    "flat `tool_calls` array, and the arguments payload may have been "
                    "truncated — resend with fewer/smaller calls rather than "
                    "re-reading its schema."
                )
                self._report_refusal(refusal)
                return Response(message=refusal, break_loop=False)

            wait_default = action not in {"start", "background", "collect"}
            wait = coerce_bool(args.get("wait"), wait_default)
            if action in {"await", "wait"}:
                wait = True

            if not wait and started_jobs:
                from helpers.task_runtime import notify_job_completion
                for job in started_jobs:
                    job.wake_on_completion = True
                    if job.state in parallel_tools.TERMINAL_STATES:
                        notify_job_completion(job)

            if not wait:
                if not started_jobs and not job_ids:
                    refusal = "Error: `wait: false` requires `tool_calls` to start new jobs."
                    self._report_refusal(refusal)
                    return Response(message=refusal, break_loop=False)
                if not job_ids:
                    return Response(
                        message=parallel_tools.format_started_jobs(started_jobs)
                        + parallel_tools.salvaged_call_note(recovery_bytes, started_count)
                        + self._skipped_note(skipped),
                        break_loop=False,
                    )
                results = await parallel_tools.await_parallel_jobs(
                    self.agent,
                    all_job_ids,
                    timeout=timeout,
                    collect=False,
                    wait=False,
                )
                self._collect_job_ids = [result["job_id"] for result in results]
                return Response(
                    message=parallel_tools.format_parallel_results(results)
                    + parallel_tools.salvaged_call_note(recovery_bytes, started_count)
                    + self._skipped_note(skipped),
                    break_loop=False,
                )

            results = await parallel_tools.await_parallel_jobs(
                self.agent,
                all_job_ids,
                timeout=timeout,
                collect=False,
                wait=True,
            )
            self._collect_job_ids = [result["job_id"] for result in results]
            return Response(
                message=parallel_tools.format_parallel_results(results)
                + parallel_tools.salvaged_call_note(recovery_bytes, started_count)
                + self._skipped_note(skipped),
                break_loop=False,
            )
        except ValueError as exc:
            # A refused batch never started a child, so nothing rendered it.
            self._report_refusal(str(exc))
            return Response(message=f"Error: {exc}", break_loop=False)

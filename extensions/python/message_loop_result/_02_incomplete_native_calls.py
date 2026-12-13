"""Reject native batches whose arguments never decode to a JSON object.

`parse_arguments` stays forgiving by design, so a truncated payload reaches
dispatch as `{"arguments": <raw>}`. Executing that commits a tool effect from a
call the provider never finished, so this guard runs before history recording or
dispatch and defers explicit output-limit recovery to `_05_truncated_response`.

Provider built-in items may already have run server-side. This guard prevents
only local dispatch; it neither rolls those effects back nor claims they did not
happen, so the warning names local tool calls explicitly.
"""

from helpers.extension import Extension
from helpers.llm_result import arguments_are_complete


class IncompleteNativeCalls(Extension):
    def execute(self, result_data=None, **kwargs):
        if (
            not self.agent
            or not isinstance(result_data, dict)
            or result_data.get("skip_default_processing")
        ):
            return
        result = result_data.get("llm_result")
        if getattr(result, "truncated", False):
            # finish_reason length/max_tokens has its own precise recovery.
            return
        calls = getattr(result, "function_calls", ())
        if not any(
            not arguments_are_complete(call.raw.get("arguments")) for call in calls
        ):
            return
        warning = self.agent.read_prompt("fw.msg_incomplete_tool_args.md")
        item = self.agent.hist_add_warning(message=warning)
        self.agent.context.log.log(
            type="warning",
            content="Incomplete native tool call arguments; retrying without executing local tools.",
            id=item.id,
        )
        result_data["skip_default_processing"] = True

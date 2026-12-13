"""Reject ambiguous native call IDs before recording or dispatching a batch."""

from helpers.extension import Extension


class DuplicateNativeCalls(Extension):
    def execute(self, result_data=None, **kwargs):
        if not self.agent or not isinstance(result_data, dict) or result_data.get("skip_default_processing"):
            return
        result = result_data.get("llm_result")
        seen = set()
        for call in getattr(result, "function_calls", ()):
            call_id = call.call_id
            if not call_id:
                continue
            if call_id in seen:
                warning = self.agent.read_prompt("fw.msg_duplicate_tool_ids.md")
                item = self.agent.hist_add_warning(message=warning)
                self.agent.context.log.log(type="warning", content="Duplicate native tool call IDs; retrying without executing tools.", id=item.id)
                result_data["skip_default_processing"] = True
                return
            seen.add(call_id)

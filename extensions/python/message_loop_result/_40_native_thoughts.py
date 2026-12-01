"""Show public commentary beside native calls in the completed generation log."""
import json

from helpers.extension import Extension
from extensions.python.before_main_llm_call._10_log_for_stream import build_heading


def _commentary_items(result) -> list[str]:
    """Provider message items holding public commentary (Responses shape)."""
    thoughts: list[str] = []
    for item in result.output_items:
        if (
            item.type != "message"
            or item.data.get("phase") not in (None, "commentary")
            or item.data.get("role") not in (None, "assistant")
        ):
            continue
        content = item.data.get("content")
        if not isinstance(content, list):
            continue
        text = "".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "output_text"
            and isinstance(block.get("text"), str)
        ).strip()
        if text:
            thoughts.append(text)
    return thoughts


class NativeThoughts(Extension):
    def execute(self, result_data, loop_data, **kwargs):
        if not self.agent or result_data.get("skip_default_processing"):
            return
        result = result_data["llm_result"]
        if not getattr(result, "function_calls", None):
            return
        log_item = loop_data.params_temporary.get("log_item_generating")
        if log_item is None:
            return

        # Responses turns carry commentary as message items; Chat Completions
        # native turns stream it as plain text, which the agent records here.
        thoughts = _commentary_items(result)
        if not thoughts:
            streamed = str(loop_data.params_temporary.get("_native_commentary") or "").strip()
            if streamed:
                thoughts = [streamed]

        try:
            action = json.loads(result.function_calls_text())
        except (TypeError, ValueError):
            return
        if thoughts:
            action = {"thoughts": thoughts, **action}

        kvps = {**(log_item.kvps or {}), **action}
        kvps.pop("step", None)
        tool_label = str(action.get("tool_name") or "").strip()
        if tool_label:
            heading = build_heading(self.agent, f"Using {tool_label}")
        else:
            heading = log_item.heading
        thought_content = "\n\n".join(thoughts) if thoughts else ""
        log_item.update(
            heading=heading,
            content=thought_content,
            kvps=kvps,
        )

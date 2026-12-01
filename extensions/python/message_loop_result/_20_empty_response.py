"""Retry empty turns and keep non-action text in the current generation."""

from __future__ import annotations

import json
import re
from typing import Any

from helpers import extract_tools
from helpers.errors import HandledException
from helpers.extension import Extension
from helpers.print_style import PrintStyle
from helpers.settings import get_settings


STATE_KEY = "_unusable_response_failures"

_META_LINE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:"
    r"let me (?:now )?(?:write|give|produce|compose|answer|respond|draft|summari[sz]e)"
    r"|i(?:'ll| will) (?:now )?(?:write|give|produce|compose|answer|respond|draft)"
    r"|now (?:write|produce) the (?:final )?(?:answer|response|reply)"
    r"|(?:final|my) (?:answer|response)\s*:?\s*$"
    r")\b",
    re.IGNORECASE,
)


def reasoning_answer_text(reasoning: str) -> str:
    """The answer a reasoning-only turn already contains, or "".

    Conservative: a short reasoning block is a scratchpad, not an answer, so only
    a substantial tail is promoted. Empty means "keep the existing retry".
    """
    text = str(reasoning or "").strip()
    if len(text) < 200:
        return ""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    if not blocks:
        return ""
    # Drop trailing self-instructions ("Let me write the final response.").
    while blocks and all(
        _META_LINE.match(line)
        for line in blocks[-1].splitlines()
        if line.strip()
    ):
        blocks.pop()
    answer = "\n\n".join(blocks).strip()
    return answer if len(answer) >= 120 else ""


class EmptyResponse(Extension):
    async def execute(self, result_data: dict[str, Any] | None = None, **kwargs: Any) -> None:
        if not self.agent or not isinstance(result_data, dict):
            return
        if result_data.get("skip_default_processing"):
            return

        llm_result = result_data.get("llm_result")
        if getattr(llm_result, "function_calls", None) or getattr(llm_result, "builtin_items", None):
            return
        response = getattr(llm_result, "response", "")
        reasoning = getattr(llm_result, "reasoning", "")
        if not isinstance(response, str) or not isinstance(reasoning, str):
            return
        has_response = bool(response.strip())
        if has_response:
            if extract_tools.extract_tool_request(response) is not None:
                return
            status, _ = extract_tools.extract_leaked_tool_request(response)
            if status not in ("clean", "quoted"):
                return  # Malformed tool intent keeps its repair/dispatch path.
            if getattr(self.agent, "_native_chat_tools", False) or getattr(
                self.agent, "_native_responses_turn", False
            ):
                # A native turn that answers in plain text is answering, not
                # misformatting. Agent.process_llm_result_tools turns that text
                # into the response call; warning here forced a second full model
                # call to repeat the same answer.
                return

        if has_response or reasoning.strip():
            text = response if has_response else reasoning
            parsed = extract_tools.json_parse_dirty(response) or {}
            thoughts = parsed.get("thoughts")
            if not isinstance(thoughts, list) or not thoughts:
                thoughts = [text]
            log_item = self.agent.loop_data.params_temporary.get("log_item_generating")
            self.agent.hist_add_ai_response(
                response if has_response else json.dumps(
                    {"thoughts": thoughts}, ensure_ascii=False, separators=(",", ":"),
                ),
                id=log_item.id if log_item else "",
                llm_result=llm_result,
            )
            if log_item is not None:
                log_item.update(content=text, thoughts=thoughts)
            # A reasoning-only turn is the expensive case: the model already wrote
            # the answer inside its reasoning, so demanding it again costs a full
            # extra model call (measured: 16 calls / 168 s in this install) and
            # leaves a "Reasoning... ||||" row that produced nothing. If the
            # reasoning carries a substantial answer, deliver it instead of
            # re-asking. Short or plan-shaped reasoning keeps the retry, which is
            # correct when the model genuinely had nothing to say yet.
            if not has_response:
                answer = reasoning_answer_text(reasoning)
                if answer:
                    # Deliver through the response tool and end the turn here.
                    # Merely filling llm_result.response left the loop one step from
                    # another model call, and `skip_default_processing` without a
                    # delivery made agent.py `continue` (the original bug). The
                    # dispatcher awaits async extensions, so this await is reached.
                    delivered = await self.agent._execute_tool_request(
                        tool_name="response",
                        tool_args={"text": answer},
                        message=answer,
                    )
                    # Store the ANSWER, not the tool return value: the loop must end with a
                    # guaranteed non-empty string, or it re-calls the model.
                    result_data["response_delivered"] = answer
                    result_data["answer_attempted"] = True
                    result_data["skip_default_processing"] = True
                    return
            warning = self.agent.read_prompt(
                "fw.msg_misformat.md" if has_response else "fw.msg_reasoning_only.md"
            )
            self.agent.hist_add_warning(message=warning)
            result_data["skip_default_processing"] = True
            return

        warning = self.agent.read_prompt("fw.msg_empty_response.md")
        PrintStyle(font_color="orange", padding=True).print(warning)
        state = self.agent.loop_data.params_persistent
        previous = state.get(STATE_KEY, {})
        previous_iteration = previous.get("iteration") if isinstance(previous, dict) else None
        count = (
            previous.get("count", 0) + 1
            if previous_iteration == self.agent.loop_data.iteration - 1
            else 1
        )
        state[STATE_KEY] = {"iteration": self.agent.loop_data.iteration, "count": count}
        limit = get_settings()["max_consecutive_unusable_responses"]
        if count >= limit:
            stop_message = self.agent.read_prompt(
                "fw.msg_unusable_response_limit.md", limit=limit
            )
            self.agent.context.log.log(type="warning", content=stop_message)
            raise HandledException(stop_message)
        self.agent.context.log.log(
            type="warning",
            content=warning,
        )
        result_data["skip_default_processing"] = True

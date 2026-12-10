"""Repair model output and refresh its log details before default processing."""

from __future__ import annotations

import json
import re
from typing import Any, override

from helpers import extract_tools
from helpers.extension import Extension
from helpers.plugins import get_plugin_config
from plugins._context_doctor.helpers.context_doctor import (
    looks_like_tool_call,
    transform_response,
    update_log_item,
)


_TOOL_NARRATION_RE = re.compile(
    r"(?i)\b(?:let me|i'?ll|i am going to|i'?m going to|let'?s)\s+"
    r"(?:check|run|look|search|read|open|inspect|test|verify|execute|try)\b"
    # Bare progress narration ("Still checking", "Checking the logs") is not an answer.
    r"|^\s*(?:still\s+)?(?:checking|looking|reading|searching|running|testing|"
    r"verifying|inspecting|opening|trying|working)\b"
)


def _plain_text_is_answer(setting: Any, response: str) -> bool:
    if setting is False:
        return False
    if setting is True:
        return True
    return not _TOOL_NARRATION_RE.search(response)


class ContextDoctor(Extension):
    @override
    def execute(self, result_data: dict[str, Any] | None = None, **kwargs: Any) -> None:
        if not self.agent or not isinstance(result_data, dict):
            return
        if result_data.get("skip_default_processing"):
            return

        # Extract LLM response
        llm_result = result_data.get("llm_result")
        # Native turns dispatch through function_calls or plain-text responses that
        # Agent.process_llm_result_tools already routes; text-JSON repair would
        # hijack them (and its plain-text fallback would loop).
        # Canonical calls already belong to the agent's policy-gated dispatcher.
        if getattr(llm_result, "function_calls", None) or getattr(llm_result, "builtin_items", None):
            return
        response = getattr(llm_result, "response", None)
        if not isinstance(response, str) or not response.strip():
            return

        # Repair response before default processing
        config = get_plugin_config("_context_doctor", agent=self.agent) or {}
        transformed = transform_response(
            response,
            suppress_xml=config.get("suppress_xml", True),
            split_thoughts=config.get("split_thoughts", True),
        )
        is_tool_call = looks_like_tool_call(response, transformed)
        raw_response = result_data.setdefault("raw_response", response)
        llm_result.response = transformed

        # Treat as raw-text fallback when no usable tool call was extracted
        if not is_tool_call:
            native_turn = getattr(self.agent, "_native_chat_tools", False) or getattr(
                self.agent, "_native_responses_turn", False
            )
            stripped = response.strip()
            structured = stripped.startswith("{") or stripped.startswith("[")
            if native_turn and not structured and _plain_text_is_answer(None, response):
                # Native turns deliver plain answers through Agent.process_llm_result_tools.
                # Repairing here meant a second full model call for the same text;
                # narration and JSON envelopes still take the retry path below.
                return
            # Leaked/truncated tool syntax is not an answer: _05_leaked_tool_call
            # owns repair, so never freeze raw markup into the final response.
            try:
                leaked_kind, _leaked = extract_tools.extract_leaked_tool_request(response)
            except Exception:
                leaked_kind = ""
            accept_plain = (
                leaked_kind in {"", "clean"}
                and _plain_text_is_answer(
                    config.get("plain_text_as_response", False), response
                )
                and not extract_tools.is_misformatted_tool_request(response)
                # Only prose may be auto-accepted: with plain_text_as_response
                # "auto", a JSON envelope has no narration marker, so it would be
                # wrapped and shown to the user as the raw JSON answer.
                and not structured
            )
            if accept_plain and transformed not in ("", "{}") and response.strip():
                # Return the plain reply as a response tool call: no second model
                # round-trip just to satisfy the tool-call protocol.
                text = response.strip()
                llm_result.response = json.dumps(
                    {"thoughts": [], "tool_name": "response", "tool_args": {"text": text}},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                log_item = self.agent.loop_data.params_temporary.get("log_item_generating")
                if log_item is not None:
                    update_log_item(
                        self.agent,
                        log_item,
                        llm_result.response,
                        update_log=config.get("update_log", False),
                        raw_response=response,
                    )
                return

            # Manually add ai response and warnings
            log_item = self.agent.loop_data.params_temporary.get("log_item_generating")
            self.agent.hist_add_ai_response(
                transformed,
                id=log_item.id if log_item else "",
                llm_result=llm_result,
            )
            if log_item is not None:
                update_log_item(
                    self.agent,
                    log_item,
                    transformed,
                    update_log=config.get("update_log", False),
                    raw_response=raw_response,
                )

            warning = self.agent.read_prompt("fw.msg_thoughts_fallback.md")
            warning_message = self.agent.hist_add_warning(message=warning)
            self.agent.context.log.log(
                type="util",
                content=self.agent.read_prompt("fw.msg_thoughts_fallback_response.md"),
                id=warning_message.id,
            )
            result_data["skip_default_processing"] = True
            return

        # Suppressed XML does not update the generating log
        params = getattr(
            getattr(self.agent, "loop_data", None), "params_temporary", None
        )
        if not isinstance(params, dict) or transformed == "{}":
            return

        # Refresh log item
        log_item = params.get("log_item_generating")
        if log_item is not None:
            update_log_item(
                self.agent,
                log_item,
                transformed,
                update_log=config.get("update_log", False),
                raw_response=raw_response,
            )

        # Extract final text from a response tool call
        try:
            parsed = json.loads(transformed)
            tool_args = parsed.get("tool_args", {}) if isinstance(parsed, dict) else {}
            response_text = (
                tool_args.get("text") if parsed.get("tool_name") == "response" else None
            )
            has_action = isinstance(parsed, dict) and bool(parsed.get("tool_name"))
        except (AttributeError, TypeError, ValueError):
            response_text = None
            has_action = False
        if not isinstance(response_text, str) or not response_text.strip():
            if not has_action:
                # JSON carrying only thoughts/headline has no dispatchable action.
                # Handing it to default processing retried with no visible feedback,
                # so the turn looked like it silently stopped. Answer with it and
                # warn, exactly like the plain-text missing-action path.
                log_item = params.get("log_item_generating")
                self.agent.hist_add_ai_response(
                    transformed,
                    id=getattr(log_item, "id", "") if log_item is not None else "",
                    llm_result=llm_result,
                )
                warning_message = self.agent.hist_add_warning(
                    message=self.agent.read_prompt("fw.msg_thoughts_fallback.md")
                )
                self.agent.context.log.log(
                    type="util",
                    content=self.agent.read_prompt("fw.msg_thoughts_fallback_response.md"),
                    id=getattr(warning_message, "id", ""),
                )
                result_data["skip_default_processing"] = True
            return

        # Create a response log item when streaming did not create one
        response_item = params.get("log_item_response")
        if response_item is None and log_item is not None:
            response_item = self.agent.context.log.log(
                type="response",
                heading=f"icon://chat {self.agent.agent_name}: Responding",
                id=getattr(log_item, "id", ""),
            )
            params["log_item_response"] = response_item
        if response_item is not None:
            response_item.update(content=response_text)

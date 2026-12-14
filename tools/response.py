import json
import time

from helpers.errors import RepairableException
from helpers.tool import Tool, Response


class ResponseTool(Tool):

    def _fallback_text(self) -> str:
        """Recover the user-visible text when the model sent an empty argument.

        Long reasoning can end with a truncated/empty `response` call. Raising
        there discards the whole turn, so fall back to what was already streamed
        (native commentary) and finally to the raw model message when it is not a
        JSON envelope.
        """
        temporary = getattr(getattr(self, "loop_data", None), "params_temporary", {}) or {}
        # The answer preview is the streaming `text` argument itself, so it is the
        # best recovery when the call arrives empty; the commentary (text before
        # the envelope) is the older, weaker fallback.
        for key in ("_native_answer_preview", "_native_commentary"):
            candidate = str(temporary.get(key) or "").strip()
            if candidate:
                return candidate
        raw = self.message if isinstance(self.message, str) else ""
        raw = raw.strip()
        if raw and not raw.lstrip().startswith("{"):
            return raw
        return ""

    # Placeholders a model emits when it has no answer: an empty container, empty
    # quotes, or JSON null. Each is a non-empty string, so it used to be delivered
    # verbatim — that is how the chat ended up showing a lone `{}` bubble.
    _PLACEHOLDER_ANSWERS = frozenset({"{}", "[]", '""', "null", "''", "None"})

    @classmethod
    def _is_empty_container(cls, text: str) -> bool:
        """True when the "answer" carries no content at all."""
        stripped = str(text or "").strip()
        if stripped in cls._PLACEHOLDER_ANSWERS:
            return True
        try:
            parsed = json.loads(stripped)
        except Exception:
            return False
        return parsed is None or (isinstance(parsed, (dict, list)) and not parsed)

    @staticmethod
    def _flatten(arguments: dict) -> dict:
        """Undo nested `tool_args` wrappers some providers emit (up to 3 levels).

        Siblings are merged, not used as a reason to skip: a call shaped
        ``{"headline": …, "tool_name": "response", "tool_args": {"text": …}}``
        used to discard the whole answer.
        """
        current = dict(arguments or {})
        for _ in range(3):
            inner = current.get("tool_args")
            if isinstance(inner, str):
                try:
                    inner = json.loads(inner)
                except Exception:
                    inner = None
            if not isinstance(inner, dict) or not inner:
                break
            merged = {k: v for k, v in current.items() if k != "tool_args"}
            merged.update(inner)
            if merged == current:
                break
            current = merged
        return current

    async def execute(self, **kwargs):
        candidates = self._flatten({**(self.args or {}), **{k: v for k, v in kwargs.items() if k in ("text", "message")}})
        for key in ("text", "message"):
            if key not in candidates and isinstance(kwargs.get(key), str):
                candidates[key] = kwargs[key]
        if not any(isinstance(candidates.get(key), str) and candidates[key].strip()
                   for key in ("text", "message")):
            # A truncated envelope can arrive as `{"tool_args": {}}` — no text key
            # at all, or only whitespace. Same outcome as `{}`: not an answer.
            candidates = {k: v for k, v in candidates.items() if v not in (None, "")}
        for key in ("text", "message"):
            message = candidates.get(key)
            if isinstance(message, str) and message.strip():
                # `{}` / `[]` / `null` is a non-answer: fall through to the streamed
                # preview/commentary (or the repairable retry) instead of rendering
                # an empty container as the final reply.
                if self._is_empty_container(message):
                    continue
                # Native turns never reach the response_stream include-alias hook,
                # so expand `§§include(path)` here for the delivered answer. A bad
                # path must not destroy the answer text.
                try:
                    from helpers.strings import replace_file_includes

                    message = replace_file_includes(message, r"§§include\(([^)]+)\)")
                except Exception:
                    pass
                return Response(message=message, break_loop=True)
        fallback = self._fallback_text()
        if fallback:
            return Response(message=fallback, break_loop=True)
        raise RepairableException(
            "response tool requires a non-empty top-level text or message string argument"
        )

    async def before_execution(self, **kwargs):
        # Streaming normally owns the response bubble; only successful calls need a fallback.
        pass

    async def after_execution(self, response, **kwargs):
        # do not add anything to the history or output
        if not self.loop_data:
            return

        # A failed `response` call (repairable error, empty args, block) does not
        # end the turn: the loop continues and another iteration answers. Retitling
        # the step and closing the bubble here would mint a duplicate "Responded"
        # row and a prematurely finished answer.
        failed = (
            str(getattr(response, "message", "") or "").startswith("Error:")
            or not getattr(response, "break_loop", False)
            # An empty answer is not an answer: retitling here minted an empty
            # "A0: Responded" row when the loop then ran another iteration.
            or not str(getattr(response, "message", "") or "").strip()
        )
        if failed:
            return

        from agent import get_response_item, set_response_item

        ctx_log = self.agent.context.log
        log = get_response_item(self.loop_data)
        # The bubble can be stale: a chat reset or an in-turn compaction mints a
        # new log guid, and LogItem.update() then silently no-ops. Recreating is
        # the only way the answer survives.
        current_guid = getattr(ctx_log, "guid", None)
        log_items = getattr(ctx_log, "logs", None)
        if log is not None and (
            (current_guid is not None and getattr(log, "guid", None) != current_guid)
            or (isinstance(log_items, list) and log not in log_items)
        ):
            log = None
        generating = self.loop_data.params_temporary.get("log_item_generating")
        if log is None:
            # Share the generating item's id so the answer bubble and the step are
            # one render unit (and branching from the answer covers the step).
            log = ctx_log.log(
                type="response",
                heading=f"icon://chat {self.agent.agent_name}: Responding",
                id=getattr(generating, "id", None) or None,
            )
            set_response_item(self.loop_data, log)
        # Always write the result: native turns may have filled this bubble with
        # commentary, and no live-response extension can supply the answer. The
        # heading changes from "Working…" to "Responding" so the bubble reads as
        # the final answer rather than in-progress narration.
        completed_at = time.time()
        log.update(
            heading=f"icon://chat {self.agent.agent_name}: Responding",
            content=response.message,
            finished=True,
            kvps={**(getattr(log, "kvps", None) or {}), "response_completed_at": completed_at},
        )

        # Belt and braces: if the write still did not land (guid changed between
        # the check above and here), persist the answer as a fresh item instead
        # of ending the turn with an empty "Responded" step.
        if str(response.message or "").strip() and not str(
            getattr(log, "content", "") or ""
        ).strip():
            fresh = ctx_log.log(
                type="response",
                heading=f"icon://chat {self.agent.agent_name}: Responding",
                content=response.message,
                kvps={"finished": True, "response_completed_at": completed_at},
            )
            set_response_item(self.loop_data, fresh)

        # Clean up generating item heading so it does not stay frozen as "Reasoning..."
        # and drop the raw envelope: the answer bubble already holds the text, so the
        # step card must not print the JSON tool call.
        gen_item = self.loop_data.params_temporary.get("log_item_generating")
        if gen_item is not None:
            gen_item.update(heading=f"{self.agent.agent_name}: Responded")
            kvps = gen_item.kvps or {}
            if str(kvps.get("tool_name") or "") == "response":
                gen_item.update(content="")

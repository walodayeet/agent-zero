"""A reasoning-only turn must not cost a second model call.

The expensive case: a model spends an entire call thinking and emits neither
content nor a tool call. `message_loop_result/_20_empty_response.py` used to
promote the reasoning as a *warning* and let the loop re-enter with the identical
prompt, so the turn paid a full extra model call (measured: 16 calls / 168 s in
this install's journals) and showed a "Reasoning... ||||" row that produced
nothing.

When that reasoning already contains a substantial answer it is now delivered as
the response instead. Short or scratchpad reasoning keeps the retry, which is
correct when the model genuinely had nothing to say yet.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "extensions/python/message_loop_result/_20_empty_response.py"


def _module():
    spec = importlib.util.spec_from_file_location("empty_response_hook", HOOK)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _big(body: str) -> str:
    return body + "\n\n" + ("A supporting detail that comfortably clears the floor. " * 3)


def test_a_substantial_reasoning_answer_is_promoted():
    hook = _module()
    answer = hook.reasoning_answer_text(_big(
        "Deploy finished: 540 notes verified, 0 problems, backups integrity-checked."
    ))
    assert answer, "a complete answer inside reasoning must be delivered"
    assert "540 notes verified" in answer


def test_trailing_self_instruction_is_not_part_of_the_answer():
    hook = _module()
    answer = hook.reasoning_answer_text(
        _big("Vault check OK 540 notes, 0 problems.") + "\n\nLet me write the final response."
    )
    assert answer
    assert "Let me write the final response" not in answer


def test_short_scratchpad_keeps_the_retry():
    """A model still thinking must still be allowed to answer again."""
    hook = _module()
    assert hook.reasoning_answer_text("Hmm, let me think about this.") == ""
    assert hook.reasoning_answer_text("") == ""


def test_plan_without_content_is_not_promoted_as_an_answer():
    """Enumerating facts to report is a plan, not the answer, when it is short."""
    hook = _module()
    plan = "Key facts to report:\n- 36 plugins\n- vault ok\n- backups ok"
    assert hook.reasoning_answer_text(plan) == ""


def test_hook_delivers_instead_of_asking_again():
    """The regression that matters: no second model call for the same text.

    The hook must deliver through the response tool exactly once and mark the turn
    handled, so agent.py returns the answer instead of iterating.
    """
    import asyncio

    hook = _module()
    reasoning = _big(
        "Deploy finished: 540 notes verified, 0 problems, backups integrity-checked."
    )

    delivered: list[dict] = []

    class _LogItem:
        id = "item"

        def update(self, **kwargs):
            pass

    class _Log:
        def log(self, **kwargs):
            pass

    class _Ctx:
        log = _Log()

    class _LoopData:
        params_temporary = {"log_item_generating": _LogItem()}
        params_persistent: dict = {}
        iteration = 1

    class _Agent:
        context = _Ctx()
        loop_data = _LoopData()

        async def _execute_tool_request(self, **kwargs):
            delivered.append(kwargs)
            return kwargs.get("message", "")

        def hist_add_ai_response(self, *args, **kwargs):
            pass

        def hist_add_warning(self, **kwargs):
            return _LogItem()

        def read_prompt(self, name, **kwargs):
            return ""

    class _LLM:
        response = ""
        function_calls = None
        builtin_items = None

    # Class bodies cannot read enclosing locals, so assign after construction.
    llm = _LLM()
    llm.reasoning = reasoning

    result_data = {"llm_result": llm}
    asyncio.run(hook.EmptyResponse(_Agent()).execute(result_data=result_data))

    assert len(delivered) == 1, "the answer must be delivered exactly once"
    assert delivered[0]["tool_name"] == "response"
    assert result_data.get("answer_attempted") is True
    assert result_data.get("response_delivered"), (
        "a non-empty answer string must be recorded, or agent.py loops again"
    )
    assert "540 notes verified" in result_data["response_delivered"]

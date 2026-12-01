"""`parallel` must find its calls in the shapes providers actually emit.

Observed live (chat skWO3Bu3): the model sent
``{"arguments": "{\\"tool_args\\": {\\"tool_calls\\": [...]}}"}`` and the tool answered
"provide `tool_calls`" while the calls sat one decode away. Some payloads had also
lost their tail, so the strict parser failed while every complete call was intact.
"""

import json

import pytest

from helpers import parallel_tools


def _flat():
    return {"tool_calls": [{"tool_name": "code_execution_tool", "tool_args": {"code": "ls"}}]}


def test_flat_tool_calls_still_work() -> None:
    calls = parallel_tools.extract_tool_calls(_flat())
    assert calls and calls[0]["tool_name"] == "code_execution_tool"


def test_nested_arguments_string_is_unwrapped() -> None:
    args = {"arguments": json.dumps({"tool_args": {"tool_calls": _flat()["tool_calls"]}})}
    calls = parallel_tools.extract_tool_calls(args)
    assert [c["tool_name"] for c in calls] == ["code_execution_tool"]


def test_truncated_payload_keeps_the_complete_calls() -> None:
    """A payload that lost its tail used to yield "no tool_calls" for the whole batch."""
    truncated = (
        '{"tool_args": {"tool_calls": ['
        '{"tool_name": "a", "tool_args": {"code": "ls"}}, '
        '{"tool_name": "b", "tool_args": {"code": "ps'
    )
    calls = parallel_tools.extract_tool_calls({"arguments": truncated})
    assert calls is not None
    assert [c.get("tool_name") for c in calls] == ["a", "b"]


def test_serialized_array_value_is_decoded() -> None:
    args = {"tool_calls": '[{"tool_name": "a", "tool_args": {}}]'}
    calls = parallel_tools.extract_tool_calls(args)
    assert calls and calls[0]["tool_name"] == "a"


def test_unusable_arguments_report_their_keys() -> None:
    """The error must name what arrived so the model can correct the shape."""
    assert parallel_tools.tool_call_arg_hint({"arguments": "x"}) == "got: ['arguments']"
    assert parallel_tools.tool_call_arg_hint({}) == "got no arguments"
    assert parallel_tools.tool_call_arg_hint(None) == "got no arguments"


def test_parallel_error_message_names_the_flat_shape_and_the_received_keys() -> None:
    import asyncio

    from helpers.tool import Response
    from tools.parallel import ParallelTool

    tool = object.__new__(ParallelTool)
    # Not decodable into calls at all: the message must name the key that arrived
    # so the model can correct the shape instead of repeating it.
    tool.args = {"payload": "x"}
    tool.agent = None

    response = asyncio.run(tool.execute())

    assert isinstance(response, Response)
    assert "tool_calls" in response.message
    assert "got: ['payload']" in response.message
    assert response.break_loop is False


def test_salvaged_batch_reports_that_a_call_may_be_missing() -> None:
    """Starting only the recovered prefix silently would drop a scheduled child."""
    truncated = (
        '{"tool_args": {"tool_calls": ['
        '{"tool_name": "a", "tool_args": {"code": "ls"}}, '
        '{"tool_name": "b", "tool_args": {"code": "ps'
    )
    calls = parallel_tools.extract_tool_calls({"arguments": truncated})
    assert calls is not None
    note = parallel_tools.salvaged_call_note()
    assert "truncated" in note
    assert "started 2" in note
    assert "Split the batch" in note


def test_clean_batch_carries_no_truncation_note() -> None:
    parallel_tools.extract_tool_calls(_flat())
    assert parallel_tools.salvaged_call_note() == ""

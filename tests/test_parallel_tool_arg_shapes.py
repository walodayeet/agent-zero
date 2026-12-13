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
    calls, _ = parallel_tools.extract_tool_calls(_flat())
    assert calls and calls[0]["tool_name"] == "code_execution_tool"


def test_nested_arguments_string_is_unwrapped() -> None:
    args = {"arguments": json.dumps({"tool_args": {"tool_calls": _flat()["tool_calls"]}})}
    calls, _ = parallel_tools.extract_tool_calls(args)
    assert [c["tool_name"] for c in calls] == ["code_execution_tool"]


def test_truncated_payload_keeps_the_complete_calls() -> None:
    """A payload that lost its tail used to yield "no tool_calls" for the whole batch."""
    truncated = (
        '{"tool_args": {"tool_calls": ['
        '{"tool_name": "a", "tool_args": {"code": "ls"}}, '
        '{"tool_name": "b", "tool_args": {"code": "ps'
    )
    calls, recovery = parallel_tools.extract_tool_calls({"arguments": truncated})
    assert calls is not None
    assert [c.get("tool_name") for c in calls] == ["a", "b"]


def test_serialized_array_value_is_decoded() -> None:
    args = {"tool_calls": '[{"tool_name": "a", "tool_args": {}}]'}
    calls, _ = parallel_tools.extract_tool_calls(args)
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
    calls, recovery = parallel_tools.extract_tool_calls({"arguments": truncated})
    assert calls is not None
    note = parallel_tools.salvaged_call_note(recovery, len(calls))
    assert "truncated" in note
    assert "accepted 2 call(s) for execution" in note
    assert "Split the batch" in note


def test_clean_batch_carries_no_truncation_note() -> None:
    calls, recovery = parallel_tools.extract_tool_calls(_flat())
    assert parallel_tools.salvaged_call_note(recovery, len(calls)) == ""


@pytest.mark.asyncio
async def test_recovery_not_shared_across_parallel_calls(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace
    from tools.parallel import ParallelTool
    from helpers.tool_actions import requested_actions

    entered = asyncio.Event()
    release = asyncio.Event()
    async def start(agent, calls):
        return [SimpleNamespace(id=str(i), state="running", wake_on_completion=False) for i, _ in enumerate(calls)]
    async def wait(agent, ids, **kwargs):
        if agent.block:
            entered.set()
            await release.wait()
        return [{"job_id": i, "state": "success"} for i in ids]
    monkeypatch.setattr(parallel_tools, "start_parallel_jobs", start)
    monkeypatch.setattr(parallel_tools, "await_parallel_jobs", wait)
    monkeypatch.setattr(parallel_tools, "format_started_jobs", lambda jobs: '{"status":"started"}')
    def make(args, block=False):
        tool = object.__new__(ParallelTool)
        tool.args, tool.agent = args, SimpleNamespace(block=block)
        tool._report_skipped_children = lambda skipped: None
        tool._report_refusal = lambda text: None
        return tool
    truncated = '{"tool_args":{"tool_calls":[{"tool_name":"wait","tool_args":{}},{"tool_name":"wait","tool_args":{"x":"partial'
    recovered = {"arguments": truncated}
    clean = {"tool_calls": [{"tool_name": "wait", "tool_args": {}}]}
    first = asyncio.create_task(make(recovered, True).execute())
    await entered.wait()
    requested_actions("local:parallel", clean)
    second = await make(clean).execute()
    release.set()
    first = await first
    assert "payload was truncated" in first.message
    assert "payload was truncated" not in second.message

    entered.clear(); release.clear()
    first = asyncio.create_task(make(clean, True).execute())
    await entered.wait()
    second = await make(recovered).execute()
    release.set()
    first = await first
    assert "payload was truncated" not in first.message
    assert "payload was truncated" in second.message

    start_response = await make({**recovered, "wait": False}).execute()
    mixed_response = await make({**recovered, "wait": False, "job_ids": ["old"]}).execute()
    status_response = await make({"job_ids": ["old"], "wait": False}).execute()
    assert "payload was truncated" in start_response.message
    assert "payload was truncated" in mixed_response.message
    assert "payload was truncated" not in status_response.message
    partial = '{"tool_args":{"tool_calls":[{"tool_name":"task","tool_args":{}},{"tool_name":"wait","tool_args":{}}'
    partial_response = await make({"arguments": partial, "wait": False}).execute()
    assert "accepted 1 call(s) for execution" in partial_response.message
    assert "tool_calls[0] task" in partial_response.message


def test_failed_wrapper_does_not_mark_clean_alternative_recovered() -> None:
    calls, recovery = parallel_tools.extract_tool_calls({
        "tool_args": '{"unrelated":',
        "arguments": json.dumps({"tool_calls": [{"tool_name": "wait", "tool_args": {}}]}),
    })
    assert calls == [{"tool_name": "wait", "tool_args": {}}]
    assert recovery == 0

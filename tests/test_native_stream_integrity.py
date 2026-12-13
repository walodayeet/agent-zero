"""Native stream integrity: incomplete/duplicate batches never commit actions.

Drives the installed SDK over loopback HTTP through the real Agent monologue,
history, extension chain and tool dispatch. Malformed payloads must be rejected
before any effect; complete calls, provider no-args, double-encoded payloads and
the documented `response` empty-argument fallback must keep working.
"""

import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from agent import Agent, AgentConfig, AgentContextType, LoopData
from helpers import extension, history
from helpers.errors import HandledException
from helpers.litellm_transport import LiteLLMTransport
from helpers.llm_result import LLMResult, parse_arguments
from helpers.log import Log
from helpers.tool import Response, Tool
from models import LiteLLMChatWrapper
from test_litellm_sdk import provider, sse

BASE = {"id": "chatcmpl-test", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o"}
INCOMPLETE = "complete JSON arguments"


class Echo(Tool):
    concurrency_safe = True

    async def execute(self, **kwargs):
        self.agent.effects.append(dict(kwargs))
        return Response(message="recorded", break_loop=False)


@pytest.fixture
def agent(monkeypatch):
    for key, value in {
        "A0_NATIVE_TOOLS": "1", "A0_PARALLEL_TOOLS": "0", "A0_LOCAL_RUNTIME": "true",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True", "LITELLM_TELEMETRY": "False",
    }.items():
        monkeypatch.setenv(key, value)
    agent = object.__new__(Agent)
    data = {}
    agent.context = SimpleNamespace(
        id="native-stream-integrity", paused=False, type=AgentContextType.USER, log=Log(), data=data,
        get_data=lambda key, *args: data.get(key),
        set_data=lambda key, value: data.update({key: value}),
    )
    agent.context_data = data
    agent.config = AgentConfig(profile="default", mcp_servers="")
    agent.data = {}
    agent.loop_data = LoopData()
    agent.history = history.History(agent)
    agent._turn_started = 1
    agent.intervention = None
    agent.effects = []
    agent.number = 0
    agent.agent_name = "A0"
    return agent


def chunk(delta, finish=None, usage=None):
    if usage is not None:
        return {**BASE, "choices": [], "usage": usage}
    return {**BASE, "choices": [{"index": 0, "finish_reason": finish, "delta": delta}]}


def call(index, call_id, name, arguments):
    return {"index": index, "id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments}}


def call_without_arguments(index, call_id, name):
    # A provider that never sent the `arguments` key at all. The transport must
    # not synthesize `{}` for it: absent and empty are indistinguishable from a
    # stream cut before the arguments arrived.
    return {"index": index, "id": call_id, "type": "function",
            "function": {"name": name}}


def echo_args(value):
    return json.dumps({"value": value})


def final_reply():
    return sse([
        chunk({"role": "assistant", "tool_calls": [
            call(0, "final", "response", json.dumps({"text": "finished"}))]}),
        chunk({}, finish="tool_calls"),
    ], done=True)


def response_item(index, item_id, call_id, name, arguments):
    return {"output_index": index, "item": {
        "id": item_id, "type": "function_call", "call_id": call_id,
        "name": name, "arguments": arguments, "status": "completed"}}


def responses_stream(calls, *, completed=True, builtin=None):
    events = [{"type": "response.created", "sequence_number": 0, "response": {
        "id": "resp_test", "object": "response", "status": "in_progress", "output": [],
        "parallel_tool_calls": False, "usage": {}}}]
    sequence = 1
    output = []
    start = 0
    if builtin is not None:
        events.append({"type": "response.output_item.added", "sequence_number": sequence,
                       "output_index": 0, "item": builtin})
        sequence += 1
        events.append({"type": "response.output_item.done", "sequence_number": sequence,
                       "output_index": 0, "item": builtin})
        sequence += 1
        output.append(dict(builtin))
        start = 1
    for offset, (item_id, call_id, name, arguments) in enumerate(calls):
        index = start + offset
        events.append({"type": "response.output_item.added", "sequence_number": sequence,
                       **response_item(index, item_id, call_id, name, "")})
        sequence += 1
        events.append({"type": "response.function_call_arguments.delta", "sequence_number": sequence,
                       "output_index": index, "item_id": item_id, "delta": arguments})
        sequence += 1
        full = response_item(index, item_id, call_id, name, arguments)
        events.append({"type": "response.output_item.done", "sequence_number": sequence,
                       "output_index": index, "item": full["item"]})
        sequence += 1
        output.append(dict(full["item"]))
    if completed:
        events.append({"type": "response.completed", "sequence_number": sequence, "response": {
            "id": "resp_test", "object": "response", "status": "completed", "output": output,
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}})
    return sse(events)


def final_responses_reply():
    return responses_stream([("fc_final", "final", "response", json.dumps({"text": "finished"}))])


async def run_turn(agent, provider, replies, monkeypatch, mode="chat_completions"):
    provider.replies.extend([(status, reply) for status, reply in replies])
    wrapper = LiteLLMChatWrapper(
        "gpt-4o", "openai", **provider.kwargs, a0_api_mode=mode,
        a0_retry_attempts=0, responses_state="local",
    )

    async def model(*, response_callback, reasoning_callback, **kwargs):
        messages = [SystemMessage(content="Test"), HumanMessage(content="Test")]
        messages.extend(HumanMessage(content=str(message.content)) for message in agent.history.all_messages())
        return await agent._call_chat_model_turn(
            messages, model_override=wrapper, explicit_caching=False,
            response_callback=response_callback, reasoning_callback=reasoning_callback,
        )

    actual_hooks = extension.call_extensions_async

    async def hooks(name, *args, **kwargs):
        if name == "message_loop_result" or name.startswith(
            "_functions/agent/Agent/handle_exception"
        ) or name.startswith("_functions/agent/Agent/hist_add_warning"):
            await actual_hooks(name, *args, **kwargs)

    async def nothing(*args, **kwargs):
        return None

    async def prompt(**kwargs):
        return []

    resolve = agent._resolve_tool_for_call
    agent._resolve_tool_for_call = lambda name, args, message: (
        Echo(agent, name, None, args, message, agent.loop_data)
        if name == "echo_fixture" else resolve(name, args, message)
    )
    monkeypatch.setattr(extension, "call_extensions_async", hooks)
    agent.call_chat_model_turn = model
    agent.prepare_prompt = prompt
    agent.handle_intervention = nothing
    agent.handle_response_stream = nothing
    agent.handle_reasoning_stream = nothing
    agent.context.task = None
    agent.last_user_message = None
    return await Agent.monologue.__wrapped__(agent)


# --- completeness rule -------------------------------------------------------


@pytest.mark.parametrize("raw", [
    {}, "{}", '{"value": "x"}', json.dumps(json.dumps({"value": "x"})),
    '{"arguments": "x"}', {"value": "x"},
])
def test_complete_arguments_preserve_forgiving_contract(raw):
    from helpers.llm_result import arguments_are_complete

    assert arguments_are_complete(raw)
    assert isinstance(parse_arguments(raw), dict)


@pytest.mark.parametrize("raw", [
    None, "", '{"value": "x"', '{"value":', "not json", "[]", 0,
])
def test_incomplete_arguments_are_flagged(raw):
    from helpers.llm_result import arguments_are_complete

    assert not arguments_are_complete(raw)
    assert isinstance(parse_arguments(raw), dict)


# --- Chat Completions --------------------------------------------------------


@pytest.mark.asyncio
async def test_complete_arguments_at_eof_execute_once(agent, provider, monkeypatch):
    reply = sse([chunk({"role": "assistant", "tool_calls": [
        call(0, "eof-complete", "echo_fixture", echo_args("x"))]})])
    assert await run_turn(agent, provider, [(200, reply), (200, final_reply())], monkeypatch) == "finished"
    assert agent.effects == [{"value": "x"}]
    assert len(provider.requests) == 2


@pytest.mark.asyncio
async def test_incomplete_arguments_at_eof_retry_before_any_action(agent, provider, monkeypatch):
    reply = sse([chunk({"role": "assistant", "tool_calls": [
        call(0, "eof-partial", "echo_fixture", '{"value": "x"')]})])
    retry = sse([
        chunk({"role": "assistant", "tool_calls": [
            call(0, "eof-partial", "echo_fixture", echo_args("x"))]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    assert await run_turn(
        agent, provider, [(200, reply), (200, retry), (200, final_reply())], monkeypatch
    ) == "finished"
    assert agent.effects == [{"value": "x"}]
    assert INCOMPLETE in json.dumps(provider.requests[1][2])
    assert len(provider.requests) == 3


@pytest.mark.asyncio
async def test_mixed_malformed_batch_commits_no_partial_effects(agent, provider, monkeypatch):
    reply = sse([
        chunk({"role": "assistant", "tool_calls": [
            call(0, "valid", "echo_fixture", echo_args("first-batch")),
            call(1, "broken", "echo_fixture", '{"value": "broken"'),
        ]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    retry = sse([
        chunk({"role": "assistant", "tool_calls": [
            call(0, "valid", "echo_fixture", echo_args("x")),
            call(1, "broken", "echo_fixture", echo_args("y")),
        ]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    assert await run_turn(
        agent, provider, [(200, reply), (200, retry), (200, final_reply())], monkeypatch
    ) == "finished"
    assert agent.effects == [{"value": "x"}, {"value": "y"}]
    assert INCOMPLETE in json.dumps(provider.requests[1][2])


@pytest.mark.asyncio
async def test_eof_after_name_with_empty_arguments_retries(agent, provider, monkeypatch):
    # The reviewer's case: the stream carried name/id but no argument prefix at
    # all, then ended. That is indistinguishable from a valid no-arg call, so
    # it must fail closed instead of letting `response` deliver the preview.
    reply = sse([
        chunk({"role": "assistant", "content": "Let me check. "}),
        chunk({"tool_calls": [call(0, "resp-empty-eof", "response", "")]}),
    ])
    assert await run_turn(agent, provider, [(200, reply), (200, final_reply())], monkeypatch) == "finished"
    assert INCOMPLETE in json.dumps(provider.requests[1][2])
    contents = [str(message.content) for message in agent.history.all_messages()]
    assert not any("Let me check." in content for content in contents)
    assert any("finished" in content for content in contents)


@pytest.mark.asyncio
async def test_eof_with_omitted_arguments_field_retries(agent, provider, monkeypatch):
    # The reviewer's exact blocker: name/id only, the `arguments` key is absent,
    # then the stream ends. The transport must preserve that absence instead of
    # synthesizing "{}", or ResponseTool delivers the streamed preview.
    reply = sse([
        chunk({"role": "assistant", "content": "Let me check. "}),
        chunk({"tool_calls": [call_without_arguments(0, "resp-absent", "response")]}),
    ])
    assert await run_turn(agent, provider, [(200, reply), (200, final_reply())], monkeypatch) == "finished"
    assert INCOMPLETE in json.dumps(provider.requests[1][2])
    contents = [str(message.content) for message in agent.history.all_messages()]
    assert not any("Let me check." in content for content in contents)
    assert any("finished" in content for content in contents)


@pytest.mark.asyncio
@pytest.mark.parametrize("omitted", [True, False])
async def test_completed_absent_or_empty_arguments_retry(agent, provider, monkeypatch, omitted):
    # A finished provider stream still must not turn an absent/empty payload into
    # a no-argument call: the protocol shape is `{}`, so both retry as a whole.
    first_call = (call_without_arguments(0, "absent", "echo_fixture")
                  if omitted else call(0, "empty", "echo_fixture", ""))
    reply = sse([
        chunk({"role": "assistant", "tool_calls": [first_call]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    retry = sse([
        chunk({"role": "assistant", "tool_calls": [
            call(0, "present", "echo_fixture", echo_args("x"))]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    assert await run_turn(
        agent, provider, [(200, reply), (200, retry), (200, final_reply())], monkeypatch
    ) == "finished"
    assert agent.effects == [{"value": "x"}]
    assert INCOMPLETE in json.dumps(provider.requests[1][2])


@pytest.mark.asyncio
async def test_repeated_incomplete_arguments_stop_at_limit(agent, provider, monkeypatch):
    malformed = sse([
        chunk({"role": "assistant", "tool_calls": [
            call(0, "bad", "echo_fixture", '{"value": "x"')]}),
    ])
    classes = extension._get_extension_classes(
        "_functions/agent/Agent/hist_add_warning/end", agent=agent
    )
    guard = next(cls for cls in classes if cls.__name__ == "StopUnusableResponseLoop")
    monkeypatch.setitem(
        guard.execute.__globals__,
        "get_settings",
        lambda: {"max_consecutive_unusable_responses": 2},
    )
    with pytest.raises(HandledException):
        await run_turn(agent, provider, [(200, malformed), (200, malformed)], monkeypatch)
    assert agent.effects == []


@pytest.mark.asyncio
async def test_completed_no_argument_chat_call_dispatches(agent, provider, monkeypatch):
    reply = sse([
        chunk({"role": "assistant", "tool_calls": [call(0, "zero", "echo_fixture", "{}")]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    assert await run_turn(agent, provider, [(200, reply), (200, final_reply())], monkeypatch) == "finished"
    assert agent.effects == [{}]


@pytest.mark.asyncio
async def test_length_truncation_keeps_output_limit_path(agent, provider, monkeypatch):
    reply = sse([
        chunk({"role": "assistant", "tool_calls": [
            call(0, "length-partial", "echo_fixture", '{"value": "x"')]}),
        chunk({}, finish="length"),
    ], done=True)
    assert await run_turn(
        agent, provider, [(200, reply), (200, final_reply())], monkeypatch
    ) == "finished"
    assert agent.effects == []
    assert "output token limit" in json.dumps(provider.requests[1][2])
    assert INCOMPLETE not in json.dumps(provider.requests[1][2])


@pytest.mark.asyncio
async def test_double_encoded_arguments_execute_once(agent, provider, monkeypatch):
    encoded = json.dumps(json.dumps({"value": "x"}))
    reply = sse([
        chunk({"role": "assistant", "tool_calls": [call(0, "double", "echo_fixture", encoded)]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    assert await run_turn(agent, provider, [(200, reply), (200, final_reply())], monkeypatch) == "finished"
    assert agent.effects == [{"value": "x"}]


@pytest.mark.asyncio
async def test_arguments_named_field_executes_once(agent, provider, monkeypatch):
    reply = sse([
        chunk({"role": "assistant", "tool_calls": [
            call(0, "named", "echo_fixture", json.dumps({"arguments": "x"}))]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    assert await run_turn(agent, provider, [(200, reply), (200, final_reply())], monkeypatch) == "finished"
    assert agent.effects == [{"arguments": "x"}]


@pytest.mark.asyncio
async def test_duplicate_fragmented_ids_retry_before_any_action(agent, provider, monkeypatch):
    reply = sse([
        chunk({"role": "assistant", "tool_calls": [
            call(0, "dup", "echo_fixture", '{"value":')]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"x"}'}}]}),
        chunk({"tool_calls": [call(1, "dup", "echo_fixture", '{"value":')]}),
        chunk({"tool_calls": [{"index": 1, "function": {"arguments": '"y"}'}}]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    retry = sse([
        chunk({"role": "assistant", "tool_calls": [
            call(0, "a", "echo_fixture", echo_args("x")),
            call(1, "b", "echo_fixture", echo_args("y")),
        ]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    assert await run_turn(
        agent, provider, [(200, reply), (200, retry), (200, final_reply())], monkeypatch
    ) == "finished"
    assert agent.effects == [{"value": "x"}, {"value": "y"}]
    assert "same tool call ID" in json.dumps(provider.requests[1][2])
    assert len(provider.requests) == 3


@pytest.mark.asyncio
async def test_malformed_response_call_retries_instead_of_delivering_preview(agent, provider, monkeypatch):
    reply = sse([
        chunk({"role": "assistant", "content": "Let me check. "}),
        chunk({"tool_calls": [call(0, "resp-bad", "response", '{"text": "Partial ans')]}),
    ])
    assert await run_turn(agent, provider, [(200, reply), (200, final_reply())], monkeypatch) == "finished"
    assert INCOMPLETE in json.dumps(provider.requests[1][2])
    contents = [str(message.content) for message in agent.history.all_messages()]
    assert not any("Partial ans" in content for content in contents)
    assert any("finished" in content for content in contents)


@pytest.mark.asyncio
async def test_complete_empty_response_keeps_forgiving_fallback(agent, provider, monkeypatch):
    reply = sse([
        chunk({"role": "assistant", "content": "Here is a preview. "}),
        chunk({"tool_calls": [call(0, "resp-empty", "response", "{}")]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    assert await run_turn(agent, provider, [(200, reply)], monkeypatch) == "Here is a preview."
    assert len(provider.requests) == 1


@pytest.mark.asyncio
async def test_retry_after_committed_effect_does_not_replay(agent, provider, monkeypatch):
    first = sse([
        chunk({"role": "assistant", "tool_calls": [
            call(0, "commit-1", "echo_fixture", echo_args("x"))]}),
        chunk({}, finish="tool_calls"),
    ], done=True)
    with pytest.raises(HandledException):
        await run_turn(agent, provider, [(200, first), (500, {"error": "gateway down"})], monkeypatch)
    assert agent.effects == [{"value": "x"}]

    assert await run_turn(agent, provider, [(200, final_reply())], monkeypatch) == "finished"
    assert agent.effects == [{"value": "x"}]
    assert "recorded" in json.dumps(provider.requests[-1][2])


# --- Responses ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_responses_duplicate_call_id_retries_before_any_action(agent, provider, monkeypatch):
    reply = responses_stream([
        ("fc_1", "dup", "echo_fixture", echo_args("x")),
        ("fc_2", "dup", "echo_fixture", echo_args("y")),
    ])
    assert await run_turn(
        agent, provider, [(200, reply), (200, final_responses_reply())], monkeypatch, mode="responses"
    ) == "finished"
    assert agent.effects == []
    assert "same tool call ID" in json.dumps(provider.requests[1][2])


@pytest.mark.asyncio
async def test_responses_incomplete_arguments_retry_before_any_action(agent, provider, monkeypatch):
    reply = responses_stream([("fc_1", "bad", "echo_fixture", '{"value": "x"')])
    retry = responses_stream([("fc_2", "good", "echo_fixture", echo_args("x"))])
    assert await run_turn(
        agent, provider, [(200, reply), (200, retry), (200, final_responses_reply())],
        monkeypatch, mode="responses",
    ) == "finished"
    assert agent.effects == [{"value": "x"}]
    assert INCOMPLETE in json.dumps(provider.requests[1][2])


@pytest.mark.asyncio
async def test_responses_builtin_item_with_malformed_local_call_retries(agent, provider, monkeypatch):
    # Provider built-ins may already have run server-side; the guard must block
    # the local malformed call and the warning must claim local-only safety. The
    # built-in is not recorded as an executed local action in the retry input.
    builtin = {"id": "ws_1", "type": "web_search_call", "status": "completed"}
    reply = responses_stream(
        [("fc_bad", "bad", "echo_fixture", '{"value": "x"')], builtin=builtin
    )
    retry = responses_stream([("fc_good", "good", "echo_fixture", echo_args("x"))])
    assert await run_turn(
        agent, provider, [(200, reply), (200, retry), (200, final_responses_reply())],
        monkeypatch, mode="responses",
    ) == "finished"
    assert agent.effects == [{"value": "x"}]
    second = json.dumps(provider.requests[1][2])
    assert "No local tool calls" in second
    assert "ws_1" not in second


@pytest.mark.asyncio
async def test_responses_completed_no_argument_call_dispatches(agent, provider, monkeypatch):
    reply = responses_stream([("fc_zero", "zero", "echo_fixture", "{}")])
    assert await run_turn(
        agent, provider, [(200, reply), (200, final_responses_reply())],
        monkeypatch, mode="responses",
    ) == "finished"
    assert agent.effects == [{}]


@pytest.mark.asyncio
async def test_responses_abrupt_eof_returns_no_partial_calls(provider):
    provider.replies.append((200, responses_stream(
        [("fc_1", "call_1", "echo_fixture", echo_args("x"))], completed=False)))
    transport = LiteLLMTransport(
        model="gpt-4o",
        messages=[{"role": "user", "content": "Test"}],
        kwargs={**provider.kwargs, "a0_api_mode": "responses", "responses_state": "local"},
    )
    with pytest.raises(RuntimeError, match="before native tool calls completed"):
        list(transport.stream())
    assert transport.last_result is None

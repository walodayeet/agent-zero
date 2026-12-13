"""Reject ambiguous native tool batches before executing any action."""

import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from agent import Agent, AgentConfig, AgentContextType, LoopData
from extensions.python.message_loop_result._01_duplicate_native_calls import DuplicateNativeCalls
from helpers import extension, history
from helpers.errors import HandledException
from helpers.litellm_transport import ChatCompletionsStreamParser, ChatCompletionsTransport, ResponsesEventParser
from helpers.llm_result import LLMResult, result_from_metadata
from helpers.log import Log
from helpers.tool import Response, Tool
from models import LiteLLMChatWrapper
from test_litellm_sdk import provider, sse
from test_message_loop_result import FakeAgent


class Echo(Tool):
    concurrency_safe = True

    async def execute(self, **kwargs):
        self.agent.effects.append(kwargs["value"])
        return Response(message="recorded", break_loop=False)


@pytest.fixture
def agent(monkeypatch):
    for key, value in {
        "A0_NATIVE_TOOLS": "1", "A0_PARALLEL_TOOLS": "1", "A0_LOCAL_RUNTIME": "true",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True", "LITELLM_TELEMETRY": "False",
    }.items():
        monkeypatch.setenv(key, value)
    agent = object.__new__(Agent)
    data = {}
    agent.context = SimpleNamespace(
        id="duplicate-test", paused=False, type=AgentContextType.USER, log=Log(), data=data,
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


@pytest.mark.asyncio
@pytest.mark.parametrize("same_args", [True, False])
@pytest.mark.parametrize("exhaust", [False, True])
async def test_duplicate_batch_retries_before_any_action(agent, provider, monkeypatch, same_args, exhaust):
    base = {"id": "chatcmpl-test", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o"}

    def call(index, call_id, value, name="echo_fixture"):
        args = {"text": value} if name == "response" else {"value": value}
        return {"index": index, "id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}

    def reply(calls):
        return sse([
            {**base, "choices": [{"index": 0, "finish_reason": None,
                                   "delta": {"role": "assistant", "tool_calls": calls}}]},
            {**base, "choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {}}]},
        ], done=True)

    duplicate = reply([call(0, "dup", "x"), call(1, "dup", "x" if same_args else "y")])
    final = duplicate if exhaust else reply([call(0, "final", "finished", "response")])
    provider.replies.extend([(200, duplicate), (200, final)])
    classes = extension._get_extension_classes("_functions/agent/Agent/hist_add_warning/end", agent=agent)
    guard = next(cls for cls in classes if cls.__name__ == "StopUnusableResponseLoop")
    monkeypatch.setitem(guard.execute.__globals__, "get_settings", lambda: {"max_consecutive_unusable_responses": 2})
    wrapper = LiteLLMChatWrapper("gpt-4o", "openai", **provider.kwargs, a0_api_mode="chat_completions",
                                 a0_retry_attempts=0, responses_state="local")

    async def model(*, response_callback, reasoning_callback, **kwargs):
        messages = [SystemMessage(content="Test"), HumanMessage(content="Test")]
        messages.extend(HumanMessage(content=str(message.content)) for message in agent.history.all_messages())
        return await agent._call_chat_model_turn(
            messages, model_override=wrapper, explicit_caching=False,
            response_callback=response_callback, reasoning_callback=reasoning_callback,
        )

    actual_hooks = extension.call_extensions_async

    async def hooks(name, who=None, **kwargs):
        if name == "message_loop_result":
            await actual_hooks(name, who, **kwargs)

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
    if exhaust:
        with pytest.raises(HandledException):
            await Agent.monologue.__wrapped__(agent)
    else:
        assert await Agent.monologue.__wrapped__(agent) == "finished"
    assert agent.effects == []
    assert len(provider.requests) == 2
    assert agent.read_prompt("fw.msg_duplicate_tool_ids.md") in json.dumps(provider.requests[1][2], ensure_ascii=False)
    assert all("dup" not in str(message.metadata) for message in agent.history.all_messages())


@pytest.mark.asyncio
async def test_distinct_ids_with_identical_arguments_execute_both(agent):
    calls = [
        {"type": "function_call", "name": "echo_fixture", "call_id": call_id,
         "arguments": '{"value":"same"}'}
        for call_id in ("first", "second")
    ]
    result = LLMResult.from_chat(response="", output_items=calls)
    data = {"llm_result": result}
    DuplicateNativeCalls(agent).execute(data)
    assert not data.get("skip_default_processing")
    agent._resolve_tool_for_call = lambda name, args, message: Echo(
        agent, name, None, args, message, agent.loop_data
    )
    await agent.process_llm_result_tools(result)
    assert agent.effects == ["same", "same"]


@pytest.mark.asyncio
async def test_fallback_ids_match_persisted_tool_results(agent):
    calls = [call(0, None), call(1, "call_0")]
    for item in calls:
        item["function"]["name"] = "echo_fixture"
    result = LLMResult.from_chat(response="", output_items=ChatCompletionsTransport.output_items(calls))
    agent._resolve_tool_for_call = lambda name, args, message: Echo(
        agent, name, None, args, message, agent.loop_data
    )
    agent.hist_add_ai_response(result.response, llm_result=result)
    await agent.process_llm_result_tools(result)
    records = [result_from_metadata(message.metadata) for message in agent.history.all_messages()]
    calls = [item.data["call_id"] for record in records if record for item in record.output_items
             if item.type == "function_call"]
    outputs = [item["call_id"] for record in records if record for item in record.input_items
               if item.get("type") == "function_call_output"]
    assert calls == ["call_0_", "call_0"]
    assert outputs == calls
    assert agent.effects == ["x", "x"]


@pytest.mark.asyncio
async def test_reusing_call_id_in_independent_turns_is_allowed(agent):
    agent._resolve_tool_for_call = lambda name, args, message: Echo(
        agent, name, None, args, message, agent.loop_data
    )
    for value in ("first", "second"):
        result = LLMResult.from_chat(response="", output_items=[{
            "type": "function_call", "name": "echo_fixture", "call_id": "reused",
            "arguments": json.dumps({"value": value}),
        }])
        data = {"llm_result": result}
        DuplicateNativeCalls(agent).execute(data)
        assert not data.get("skip_default_processing")
        await agent.process_llm_result_tools(result)
    assert agent.effects == ["first", "second"]


def call(index, call_id):
    result = {"index": index, "type": "function", "function": {"name": "echo", "arguments": '{"value":"x"}'}}
    if call_id is not None:
        result["id"] = call_id
    return result


@pytest.mark.parametrize("ids,expected", [
    ([None, "call_0"], ["call_0_", "call_0"]),
    (["call_1", None], ["call_1", "call_1_"]),
    ([None, None], ["call_0", "call_1"]),
    (["x", "y"], ["x", "y"]),
])
def test_missing_id_does_not_collide_with_explicit_id(ids, expected):
    items = ChatCompletionsTransport.output_items([call(i, value) for i, value in enumerate(ids)])
    assert [item["call_id"] for item in items] == expected
    data = {"llm_result": LLMResult.from_chat(response="", output_items=items)}
    fake = FakeAgent("")
    fake.read_prompt = lambda *_args, **_kwargs: "retry with distinct IDs"
    DuplicateNativeCalls(fake).execute(data)
    assert not data.get("skip_default_processing")


def test_streamed_fragments_form_one_call():
    parser = ChatCompletionsStreamParser()
    chunks = [
        ({"tool_calls": [{"index": 0, "id": "id", "function": {"name": "echo", "arguments": '{"value":'}}]}, None),
        ({"tool_calls": [{"index": 0, "function": {"arguments": '"x"}'}}]}, None),
        ({}, "tool_calls"),
    ]
    for delta, finish in chunks:
        parser.parse({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})
    result = LLMResult.from_chat(response="", output_items=parser.output_items())
    assert len(result.function_calls) == 1
    assert result.function_calls[0].arguments == {"value": "x"}
    data = {"llm_result": result}
    fake = FakeAgent("")
    fake.read_prompt = lambda *_args, **_kwargs: "retry with distinct IDs"
    DuplicateNativeCalls(fake).execute(data)
    assert not data.get("skip_default_processing")


@pytest.mark.parametrize("duplicate", [False, True])
def test_responses_items_and_completed_event_do_not_duplicate_calls(duplicate):
    parser = ResponsesEventParser()
    items = [{"id": f"item{i}", "type": "function_call", "call_id": "shared", "name": "echo",
              "arguments": '{"value":"x"}'} for i in range(2 if duplicate else 1)]
    for index, item in enumerate(items):
        parser.parse({"type": "response.output_item.added", "output_index": index, "item": {**item, "arguments": ""}})
        parser.parse({"type": "response.function_call_arguments.delta", "output_index": index,
                      "item_id": item["id"], "delta": item["arguments"]})
        parser.parse({"type": "response.output_item.done", "output_index": index, "item": item})
    parser.parse({"type": "response.completed", "response": {"id": "resp", "status": "completed", "output": items}})
    result = LLMResult.from_response(parser.finish())
    assert len(result.function_calls) == len(items)
    data = {"llm_result": result}
    fake = FakeAgent("")
    fake.read_prompt = lambda *_args, **_kwargs: "retry with distinct IDs"
    DuplicateNativeCalls(fake).execute(data)
    assert bool(data.get("skip_default_processing")) is duplicate

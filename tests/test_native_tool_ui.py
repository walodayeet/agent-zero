from types import SimpleNamespace

import pytest

from helpers.litellm_transport import ChatCompletionsStreamParser, LiteLLMTransport


def _chunk(delta, finish=None):
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish, message=None)],
        usage=None,
    )


def _tc(index, name=None, args=None):
    return SimpleNamespace(
        index=index, id=None, type="function",
        function=SimpleNamespace(name=name, arguments=args),
    )


def test_parser_preview_is_opt_in_and_finish_delivers_the_envelope():
    parser = ChatCompletionsStreamParser()
    parser.parse(_chunk(SimpleNamespace(content=None, tool_calls=[_tc(0, "run_shell")])))
    mid = parser.parse(_chunk(SimpleNamespace(content=None, tool_calls=[_tc(0, None, '{"code":"x"}')])))
    assert mid["response_delta"] == ""
    done = parser.parse(
        _chunk(SimpleNamespace(content=None, tool_calls=[_tc(0, None, "}")]), finish="tool_calls")
    )
    assert '"run_shell"' in done["response_delta"]


def test_parser_preview_streams_partial_envelope_when_enabled():
    parser = ChatCompletionsStreamParser(live_tool_preview=True)
    parser.parse(_chunk(SimpleNamespace(content=None, tool_calls=[_tc(0, "run_shell")])))
    mid = parser.parse(_chunk(SimpleNamespace(content=None, tool_calls=[_tc(0, None, '{"code":"echo hi"}')])))
    assert '"tool_name":"run_shell"' in mid["response_delta"]
    assert '"echo hi"' in mid["response_delta"]


def test_finish_chunk_wins_even_after_commentary(monkeypatch):
    """Commentary before a native call must not swallow the completed envelope."""
    parser = ChatCompletionsStreamParser()
    parser.parse(_chunk(SimpleNamespace(content="Checking the host.", tool_calls=None)))
    out = parser.parse(
        _chunk(SimpleNamespace(content=None, tool_calls=[_tc(0, "code_execution_tool", "{}")]), finish="tool_calls")
    )
    assert '"code_execution_tool"' in out["response_delta"]


def test_chat_native_prompt_projection_is_request_local():
    replacements = {"JSON PROTOCOL BLOCK": "NATIVE PROTOCOL BLOCK"}
    messages = [
        {"role": "system", "content": "HEAD\nJSON PROTOCOL BLOCK\nTAIL"},
        {"role": "user", "content": "hi"},
    ]
    transport = LiteLLMTransport(
        model="openai/deepseek-v4.1-flash",
        messages=[dict(m) for m in messages],
        kwargs={
            "api_base": "http://127.0.0.1:1/v1",
            "api_key": "k",
            "a0_api_mode": "chat",
            "a0_native_tools_prompt": True,
            "responses_prompt_replacements": replacements,
        },
    )
    assert "NATIVE PROTOCOL BLOCK" in transport.messages[0]["content"]
    assert "JSON PROTOCOL BLOCK" not in transport.messages[0]["content"]
    assert transport.live_tool_preview is False  # no tools passed on this request


def test_responses_turns_keep_their_replacement_map():
    transport = LiteLLMTransport(
        model="openai/gpt-test",
        messages=[{"role": "system", "content": "SYSTEM"}],
        kwargs={
            "api_base": "http://127.0.0.1:1/v1",
            "api_key": "k",
            "a0_api_mode": "responses",
            "responses_prompt_replacements": {"SYSTEM": "NATIVE"},
        },
    )
    assert transport.kwargs.get("responses_prompt_replacements") == {"SYSTEM": "NATIVE"}


@pytest.mark.asyncio
async def test_response_tool_always_writes_the_answer(monkeypatch):
    from helpers.tool import Response
    from tools.response import ResponseTool

    updates = []

    class Item:
        id = "bubble"

        def update(self, **kwargs):
            updates.append(kwargs)

    tool = object.__new__(ResponseTool)
    tool.agent = SimpleNamespace(agent_name="A0", context=SimpleNamespace(log=SimpleNamespace(log=lambda **k: Item())))
    tool.loop_data = SimpleNamespace(params_temporary={"log_item_response": Item()})

    await tool.after_execution(Response(message="final answer", break_loop=True))
    update = updates[-1]
    assert update["content"] == "final answer"
    assert update["finished"] is True
    # The bubble may have been "Working…" commentary; completion retitles it.
    assert update["heading"].endswith("Responding")


@pytest.mark.asyncio
async def test_native_commentary_streams_but_never_leaks_tool_json(monkeypatch):
    import agent as agent_module
    from agent import Agent
    from helpers.llm_result import LLMResult

    agent = object.__new__(Agent)
    log_items = []

    class Item:
        id = "x"

        def update(self, **kwargs):
            log_items.append(("update", kwargs))

    agent.context = SimpleNamespace(
        streaming_agent=None, task=None,
        log=SimpleNamespace(log=lambda **k: Item()),
    )
    agent.last_user_message = None
    agent.agent_name = "A0"
    agent._native_chat_tools = True
    bubble = []
    generating = []

    class GenItem:
        id = "gen"
        heading = "A0: Calling LLM..."
        kvps = {}

        def update(self, **kwargs):
            for key, value in kwargs.items():
                setattr(self, key, value)

    async def call_extensions(point, _agent=None, **kwargs):
        if point == "before_main_llm_call":
            item = GenItem()
            generating.append(item)
            kwargs["loop_data"].params_temporary["log_item_generating"] = item
        return None

    async def no_prompt(**_kwargs):
        return []

    async def call_model(*, response_callback, reasoning_callback, **_kwargs):
        agent._native_chat_tools = True
        await response_callback("Checking function foo() { return 1; }.", "Checking function foo() { return 1; }.")
        await response_callback(
            '{"tool_name":"code_execution_tool"',
            'Checking function foo() { return 1; }.{"tool_name":"code_execution_tool"',
        )
        return LLMResult(response="")

    async def noop(*_a, **_k):
        return None

    async def bubble_write(text):
        bubble.append(text)

    async def finish(_result):
        return "done"

    monkeypatch.setattr(agent_module.extension, "call_extensions_async", call_extensions)
    agent.prepare_prompt = no_prompt
    agent.handle_intervention = noop
    agent.call_chat_model_turn = call_model
    agent.handle_response_stream = noop
    agent.handle_reasoning_stream = noop
    agent.hist_add_ai_response = lambda *_a, **_k: SimpleNamespace(id="")
    agent._remember_llm_result_state = lambda *_a: None
    agent.process_llm_result_tools = finish
    agent._native_bubble_write = bubble_write

    await Agent.monologue.__wrapped__(agent)
    # The public text streams (code braces included) and the tool envelope never
    # reaches the bubble, even when the same stream mixes commentary and a call.
    assert bubble, "commentary must reach the answer bubble"
    assert bubble[0] == "Checking function foo() { return 1; }."
    assert all("tool_name" not in text for text in bubble)
    # The step must not stay titled "Calling LLM..." for the whole native turn.
    assert generating and generating[-1].heading == "A0: Responding..."


def test_empty_response_ignores_pure_native_calls():
    from extensions.python.message_loop_result._20_empty_response import EmptyResponse
    from helpers.llm_result import LLMResult

    agent = SimpleNamespace(
        agent_name="A0",
        read_prompt=lambda _n: "warning",
        hist_add_warning=lambda **_kw: SimpleNamespace(id="w"),
        context=SimpleNamespace(log=SimpleNamespace(log=lambda **kw: None)),
        loop_data=SimpleNamespace(iteration=1, params_persistent={}),
    )
    result_data = {
        "llm_result": LLMResult(
            response="",
            reasoning="thinking",
            output_items=[SimpleNamespace(type="function_call", name="t", data={"name": "t", "arguments": {}})],
        )
    }
    EmptyResponse(agent=agent).execute(result_data)
    assert not result_data.get("skip_default_processing")


def _log_item():
    from types import SimpleNamespace as NS

    updates = []

    class Item:
        id = "gen"
        heading = "A0: Calling LLM..."
        kvps = {}

        def update(self, **kwargs):
            updates.append(kwargs)
            if "kvps" in kwargs:
                self.kvps = kwargs["kvps"]
            if "heading" in kwargs:
                self.heading = kwargs["heading"]
            if "content" in kwargs:
                self.content = kwargs["content"]

    item = Item()
    item.updates = updates
    return item


def test_native_thoughts_fills_tool_details_from_chat_native_commentary():
    """Chat-native turns must produce tool name/args/kvps so the UI step detail works."""
    from types import SimpleNamespace as NS

    from extensions.python.message_loop_result._40_native_thoughts import NativeThoughts
    from helpers.llm_result import LLMResult

    item = _log_item()
    loop = SimpleNamespace(params_temporary={"log_item_generating": item, "_native_commentary": "Checking the host."})
    result = LLMResult(
        response="",
        output_items=[
            NS(
                type="function_call",
                data={
                    "type": "function_call",
                    "name": "code_execution_tool",
                    "arguments": '{"runtime":"terminal","code":"uname -a"}',
                    "call_id": "call_1",
                },
            )
        ],
    )
    NativeThoughts(agent=SimpleNamespace(agent_name="A0")).execute({"llm_result": result}, loop)

    assert item.heading == "A0: Using code_execution_tool"
    assert item.kvps["tool_name"] == "code_execution_tool"
    assert item.kvps["tool_args"] == {"runtime": "terminal", "code": "uname -a"}
    assert item.kvps["thoughts"] == ["Checking the host."]
    assert item.content == "Checking the host."


def test_native_thoughts_still_handles_responses_style_message_items():
    from types import SimpleNamespace as NS

    from extensions.python.message_loop_result._40_native_thoughts import NativeThoughts
    from helpers.llm_result import LLMResult

    item = _log_item()
    loop = SimpleNamespace(params_temporary={"log_item_generating": item})
    result = LLMResult(
        response="",
        output_items=[
            NS(
                type="message",
                data={
                    "type": "message",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": "Searching now."}],
                },
            ),
            NS(
                type="function_call",
                data={"type": "function_call", "name": "search_engine", "arguments": '{"query":"a0"}', "call_id": "c"},
            ),
        ],
    )
    NativeThoughts(agent=SimpleNamespace(agent_name="A0")).execute({"llm_result": result}, loop)
    assert item.kvps["thoughts"] == ["Searching now."]
    assert item.kvps["tool_name"] == "search_engine"


def test_envelope_arguments_are_unwrapped_only_for_real_action_tools():
    from helpers.llm_result import parse_arguments, unwrap_envelope_arguments

    raw = '{"tool_args": {"runtime": "terminal", "code": "ls"}}'
    parsed = parse_arguments(raw)
    assert parsed == {"tool_args": {"runtime": "terminal", "code": "ls"}}
    assert unwrap_envelope_arguments("code_execution_tool", parsed) == {
        "runtime": "terminal",
        "code": "ls",
    }
    # `task` legitimately declares `tool_args`; never unwrap it.
    assert unwrap_envelope_arguments("task", parsed) == parsed
    # A generic `args` key stays untouched (MCP tools can declare it).
    assert unwrap_envelope_arguments("mcp_tool", {"args": {"query": "x"}}) == {
        "args": {"query": "x"}
    }
    # Sibling keys must not block the unwrap: providers echo the envelope with
    # headline/tool_name next to tool_args, which used to discard the answer.
    assert unwrap_envelope_arguments("x", {"tool_args": {"a": 1}, "other": 2}) == {
        "a": 1,
        "other": 2,
    }


def test_tool_preview_chunks_never_accumulate_into_the_answer():
    """Preview envelopes are display-only; they must not leak into result.response."""
    from models import ChatGenerationResult

    result = ChatGenerationResult()
    result.add_chunk({"response_delta": "Looking up the host.", "reasoning_delta": ""})
    result.add_chunk(
        {
            "response_delta": '{"tool_name":"code_execution_tool","tool_args":{"code":"uname',
            "reasoning_delta": "",
            "is_tool_preview": True,
        }
    )
    result.add_chunk(
        {
            "response_delta": '{"tool_name":"code_execution_tool","tool_args":{"code":"uname -s"}}',
            "reasoning_delta": "",
            "is_tool_preview": True,
        }
    )
    assert result.response == "Looking up the host."


def test_stream_step_bounds_the_number_of_updates():
    """A long stream must not produce thousands of full-text re-renders."""
    import agent as agent_mod

    small = agent_mod._stream_step(100)
    large = agent_mod._stream_step(200_000)
    assert small == agent_mod._RESPONSE_STREAM_UPDATE_CHARS
    assert large >= 1000
    # Worst case updates for a 200k-char stream stay near the budget.
    assert 200_000 / large <= agent_mod._STREAM_MAX_UPDATES + 1


@pytest.mark.asyncio
async def test_response_tool_recovers_text_when_argument_is_missing():
    """Long reasoning can end with an empty response call; the answer must survive."""
    from types import SimpleNamespace as NS

    from helpers.tool import Response, Tool
    from tools.response import ResponseTool

    log_updates = []

    class Item:
        id = "bubble"

        def update(self, **kwargs):
            log_updates.append(kwargs)

    tool = object.__new__(ResponseTool)
    tool.agent = NS(agent_name="A0", context=NS(log=NS(log=lambda **k: Item())))
    tool.args = {}
    tool.message = '{"tool_name":"response","tool_args":{}}'
    tool.loop_data = NS(params_temporary={"_native_commentary": "Final answer text."})

    response = await tool.execute()
    assert isinstance(response, Response)
    assert response.message == "Final answer text."
    assert response.break_loop is True


@pytest.mark.asyncio
async def test_repairable_tool_error_becomes_a_tool_message():
    """A repairable failure must not end the turn."""
    from types import SimpleNamespace as NS

    from agent import Agent
    from helpers.errors import RepairableException

    agent = object.__new__(Agent)
    agent.loop_data = NS(current_tool=None)
    response = agent._tool_error_response(RepairableException("bad args"))
    assert "bad args" in response.message
    assert response.break_loop is False


def test_repairable_errors_are_short_and_capped(monkeypatch):
    """Repeated invalid tool args must end the turn, not loop with tracebacks."""
    from types import SimpleNamespace as NS

    from agent import Agent
    from helpers.errors import RepairableException

    agent = object.__new__(Agent)
    agent.loop_data = NS(current_tool=None)
    agent._repairable_tool_errors = 0
    monkeypatch.setenv("A0_REPAIRABLE_TOOL_ERROR_LIMIT", "2")

    first = agent._tool_error_response(RepairableException("response tool requires text"))
    assert first.break_loop is False
    assert first.message == "Error: response tool requires text"
    assert "Traceback" not in first.message

    second = agent._tool_error_response(RepairableException("response tool requires text"))
    assert second.break_loop is True
    assert second.message.startswith("Stopped: 2 consecutive tool calls failed")


def test_response_call_arguments_stream_as_visible_text():
    """A native `response` call must stream its `text` argument to the UI."""
    from types import SimpleNamespace as NS

    from helpers.litellm_transport import ChatCompletionsStreamParser

    parser = ChatCompletionsStreamParser(live_tool_preview=True)
    parser.parse(_chunk(NS(content=None, tool_calls=[_tc(0, "response")])))
    first = parser.parse(
        _chunk(NS(content=None, tool_calls=[_tc(0, None, '{"text": "Hello wor')]))
    )
    assert first.get("response_text_preview") == "Hello wor"
    assert first.get("response_preview") == "Hello wor"

    second = parser.parse(
        _chunk(NS(content=None, tool_calls=[_tc(0, None, 'ld\\n\\nSecond para')]))
    )
    assert second["response_text_preview"] == "Hello world\n\nSecond para"
    # Preview chunks remain display-only.
    assert second.get("is_tool_preview") is True


@pytest.mark.asyncio
async def test_response_tool_flattens_doubly_nested_arguments():
    from types import SimpleNamespace as NS

    from tools.response import ResponseTool

    tool = object.__new__(ResponseTool)
    tool.agent = NS(agent_name="A0", context=NS(log=NS(log=lambda **k: NS(id="b", update=lambda **kw: None))))
    tool.args = {"tool_args": {"tool_args": {"text": "answer body"}}}
    tool.message = ""
    tool.loop_data = NS(params_temporary={})
    response = await tool.execute()
    assert response.message == "answer body"
    assert response.break_loop is True


@pytest.mark.asyncio
async def test_stream_idle_watchdog_aborts_a_stalled_provider():
    """A silent provider must raise a clear error instead of hanging the turn."""
    import asyncio

    from models import _stream_with_idle_timeout

    async def stalled():
        yield {"response_delta": "hello", "reasoning_delta": ""}
        await asyncio.sleep(30)
        yield {"response_delta": "never", "reasoning_delta": ""}

    received = []
    with pytest.raises(RuntimeError, match="Model stream stalled"):
        async for item in _stream_with_idle_timeout(stalled(), 0.2):
            received.append(item)
    assert received == [{"response_delta": "hello", "reasoning_delta": ""}]


@pytest.mark.asyncio
async def test_answer_bubble_handle_survives_iterations():
    """params_temporary is wiped per iteration; the bubble must not be recreated."""
    from types import SimpleNamespace

    from agent import Agent, get_response_item, set_response_item

    loop = SimpleNamespace(params_temporary={}, params_persistent={})
    item = SimpleNamespace(id="bubble")
    set_response_item(loop, item)

    # framework clears temporary params between iterations
    loop.params_temporary = {}
    assert get_response_item(loop) is item


@pytest.mark.asyncio
async def test_native_bubble_write_reuses_the_persistent_item(monkeypatch):
    from types import SimpleNamespace

    import agent as agent_module
    from agent import Agent, get_response_item

    created = []

    class Item:
        id = "bubble"
        kvps = {}

        def update(self, **kwargs):
            self.kwargs = kwargs

    agent = object.__new__(Agent)
    agent.agent_name = "A0"
    agent.loop_data = SimpleNamespace(params_temporary={}, params_persistent={})
    agent.context = SimpleNamespace(
        log=SimpleNamespace(log=lambda **kw: created.append(kw) or Item())
    )

    await agent._native_bubble_write("first")
    assert len(created) == 1
    loop = agent.loop_data
    loop.params_temporary = {}  # next iteration
    await agent._native_bubble_write("first and second")
    assert len(created) == 1, "a new iteration must not create a second bubble"
    assert get_response_item(loop) is not None


def test_double_encoded_arguments_are_decoded():
    from helpers.llm_result import parse_arguments

    inner = '{"runtime": "terminal", "code": "echo hi"}'
    once = '{"tool_args": ' + inner + '}'
    twice = '"' + once.replace('"', '\\"') + '"'

    assert parse_arguments(inner) == {"runtime": "terminal", "code": "echo hi"}
    assert parse_arguments(once) == {"tool_args": {"runtime": "terminal", "code": "echo hi"}}
    assert parse_arguments(twice) == {"tool_args": {"runtime": "terminal", "code": "echo hi"}}


def test_non_json_arguments_still_wrap_for_visibility():
    from helpers.llm_result import parse_arguments

    assert parse_arguments("not json at all") == {"arguments": "not json at all"}


def test_wrapped_arguments_key_is_decoded_and_unwrapped():
    from helpers.llm_result import unwrap_envelope_arguments

    raw = {"arguments": '{"tool_calls": [{"tool_name": "code_execution_tool"}]}'}
    assert unwrap_envelope_arguments("parallel", raw) == {
        "tool_calls": [{"tool_name": "code_execution_tool"}]
    }

    nested = {"arguments": '{"tool_args": {"text": "answer"}}'}
    assert unwrap_envelope_arguments("response", nested) == {"text": "answer"}


def test_wrapped_arguments_never_breaks_task():
    from helpers.llm_result import unwrap_envelope_arguments

    raw = {"arguments": '{"tool_args": {"a": 1}}'}
    assert unwrap_envelope_arguments("task", raw) == raw


@pytest.mark.asyncio
async def test_answer_bubble_is_finalized_when_the_turn_ends_without_response():
    from types import SimpleNamespace

    from agent import Agent, set_response_item
    from extensions.python.monologue_end._05_finalize_answer_bubble import FinalizeAnswerBubble

    class Item:
        id = "bubble"
        heading = "A0: Working…"
        content = "partial commentary"
        kvps = {"finished": False}

        def update(self, **kwargs):
            for key, value in kwargs.items():
                setattr(self, key, value)

    item = Item()
    loop = SimpleNamespace(params_temporary={}, params_persistent={})
    set_response_item(loop, item)
    agent = SimpleNamespace(agent_name="A0", loop_data=loop)

    await FinalizeAnswerBubble(agent=agent).execute(loop_data=loop)

    assert item.kvps["finished"] is True
    assert item.heading.endswith("Responding")


def test_partial_envelope_openers_never_reach_the_bubble():
    from helpers.native_preview import native_visible_text

    assert native_visible_text("working.{") == "working."
    assert native_visible_text('working.{"') == "working."
    assert native_visible_text('working.{"tool_na') == "working."
    assert native_visible_text("code { return 1; }") == "code { return 1; }"


@pytest.mark.asyncio
async def test_failed_response_call_keeps_the_step_and_bubble_open():
    """A repairable `response` error must not mint a "Responded" step."""
    from types import SimpleNamespace

    from helpers.tool import Response
    from tools.response import ResponseTool

    class Gen:
        id = "gen"
        heading = "A0: Reasoning..."
        kvps = {"tool_name": "response"}

        def __init__(self):
            self.updated = {}

        def update(self, **kwargs):
            self.updated.update(kwargs)
            for key, value in kwargs.items():
                setattr(self, key, value)

    gen = Gen()
    loop = SimpleNamespace(params_temporary={"log_item_generating": gen}, params_persistent={})
    tool = object.__new__(ResponseTool)
    tool.agent = SimpleNamespace(agent_name="A0", context=SimpleNamespace(log=SimpleNamespace(log=lambda **kw: Gen())))
    tool.loop_data = loop

    await tool.after_execution(Response(message="Error: response tool requires text", break_loop=False))

    assert gen.updated == {}, "no retitle / no finished flip on a failed response"
    assert "log_item_response" not in loop.params_persistent


@pytest.mark.asyncio
async def test_empty_break_loop_answer_does_not_end_the_turn_or_retitle():
    """A `response` call with no text must not mint an empty "Responded" row."""
    from types import SimpleNamespace

    from helpers.tool import Response
    from tools.response import ResponseTool

    class Gen:
        id = "gen"
        heading = "A0: Reasoning..."
        kvps = {"tool_name": "response"}

        def __init__(self):
            self.updated = {}

        def update(self, **kwargs):
            self.updated.update(kwargs)

    gen = Gen()
    loop = SimpleNamespace(params_temporary={"log_item_generating": gen}, params_persistent={})
    tool = object.__new__(ResponseTool)
    tool.agent = SimpleNamespace(agent_name="A0", context=SimpleNamespace(log=SimpleNamespace(log=lambda **kw: Gen())))
    tool.loop_data = loop

    await tool.after_execution(Response(message="   ", break_loop=True))

    assert gen.updated == {}
    assert "log_item_response" not in loop.params_persistent


@pytest.mark.asyncio
async def test_repeated_empty_answers_are_bounded():
    """A model stuck on empty answers must stop, not loop forever."""
    from helpers.tool import Response, Tool
    from initialize import initialize_agent

    class Empty(Tool):
        async def execute(self, **kwargs):
            return Response(message="", break_loop=True)

    from agent import AgentContext

    ctx = AgentContext(config=initialize_agent(), id="empty-strikes", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        agent = ctx.get_agent()
        agent.loop_data.current_tool = Empty(agent=agent, name="response", method=None, args={}, message="", loop_data=None)

        # Real `response` tool: empty args raise a repairable error, capped at 3.
        results = [await agent._execute_tool_request("response", {"text": ""}, "") for _ in range(3)]
        assert results[0] is None and results[1] is None
        assert results[2] and results[2].startswith("Stopped")

        # A tool that returns an empty break_loop Response (no exception) is bounded too.
        agent._empty_answer_strikes = 0
        strikes = [agent._empty_answer_strike() for _ in range(3)]
        assert strikes[0] is None and strikes[1] is None
        assert strikes[2].startswith("Stopped after 3 empty answers")
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
async def test_empty_answer_strikes_reset_per_turn():
    """Leftover strikes from a turn that ended early must not shorten the next one."""
    from initialize import initialize_agent
    from agent import AgentContext

    ctx = AgentContext(config=initialize_agent(), id="strike-reset", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        agent = ctx.get_agent()
        agent._empty_answer_strikes = 2
        agent._repairable_tool_errors = 2

        agent._reset_turn_counters()

        assert agent._empty_answer_strikes == 0
        assert agent._repairable_tool_errors == 0
    finally:
        AgentContext.remove(ctx.id)


def test_stopped_turn_finalizes_the_spinning_step():
    """A stop kills the task, so monologue_end is skipped; the step must not spin."""
    from initialize import initialize_agent
    from agent import AgentContext

    ctx = AgentContext(config=initialize_agent(), id="stop-step", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        agent = ctx.get_agent()
        updates = []

        class Item:
            heading = "A0: Reasoning... |||||"
            kvps = {"reasoning": "...", "step": "citation"}

            def update(self, **kwargs):
                updates.append(kwargs)
                self.heading = kwargs.get("heading", self.heading)

        item = Item()
        agent.loop_data.params_temporary["log_item_generating"] = item

        agent._finalize_generating_step("stopped")
        assert item.heading == "A0: Stopped"

        # Already-answered steps are left alone.
        answered = Item()
        answered.heading = "A0: Responded"
        agent.loop_data.params_temporary["log_item_generating"] = answered
        agent._finalize_generating_step("stopped")
        assert answered.heading == "A0: Responded"
    finally:
        AgentContext.remove(ctx.id)


def test_stopped_turn_is_persisted_to_disk(isolated_chat_storage):
    """A killed task skips message_loop_end, so the chat must be saved here."""
    import json
    from pathlib import Path

    from initialize import initialize_agent
    from agent import AgentContext

    ctx = AgentContext(config=initialize_agent(), id="persist-stopped", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    chat_file = isolated_chat_storage / ctx.id / "chat.json"
    try:
        ctx.log.log(type="info", content="stopped before the first save")
        ctx.task = None  # killed: no live task

        ctx.get_agent()._persist_post_mortem("stopped")

        assert chat_file.exists(), "stopped turn was not persisted"
        assert json.loads(chat_file.read_text())["id"] == ctx.id
    finally:
        AgentContext.remove(ctx.id)
        import shutil

        shutil.rmtree(chat_file.parent, ignore_errors=True)


def test_superseded_steps_are_finalized_at_turn_end():
    """An item left over from a superseded iteration must not spin forever."""
    from initialize import initialize_agent
    from agent import AgentContext

    ctx = AgentContext(config=initialize_agent(), id="stale-step", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        stale = ctx.log.log(type="agent", heading="A0: Calling LLM...", content="", kvps={})
        answered = ctx.log.log(type="agent", heading="A0: Responded", content="", kvps={})
        ctx.get_agent().loop_data.params_temporary.pop("log_item_generating", None)

        ctx.get_agent()._finalize_generating_step("ok")

        assert stale.heading == "A0: Superseded"
        assert answered.heading == "A0: Responded"
    finally:
        AgentContext.remove(ctx.id)

def test_finalization_does_not_relabel_previous_turns():
    from agent import AgentContext
    from initialize import initialize_agent

    ctx = AgentContext(config=initialize_agent(), id="old-step", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        agent = ctx.get_agent()
        old = ctx.log.log(type="agent", heading="A0: Thinking about the solution")
        agent._turn_log_start = len(ctx.log.logs)
        agent._finalize_generating_step("ok")
        assert old.heading == "A0: Thinking about the solution"
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
async def test_legacy_tool_call_preserves_generation_details(monkeypatch):
    from agent import AgentContext
    from initialize import initialize_agent
    from helpers.tool import Response

    ctx = AgentContext(config=initialize_agent(), id="tool-step-details", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        agent = ctx.get_agent()
        item = ctx.log.log(type="agent", heading="A0: Calling LLM...", kvps={})
        agent.loop_data.params_temporary["log_item_generating"] = item

        class FakeTool:
            async def before_execution(self, **kwargs): pass
            async def execute(self, **kwargs): return Response(message="ok", break_loop=False)
            async def after_execution(self, response): pass

        monkeypatch.setattr(agent, "get_tool", lambda **kwargs: FakeTool())
        monkeypatch.setattr(agent, "handle_intervention", lambda *args: _async_noop())
        await agent.process_tools('{"tool_name":"example", "tool_args":{"query":"hello"}}')
        agent._finalize_generating_step("ok")
        assert item.heading == "A0: Using example"
        assert item.kvps["tool_args"] == {"query": "hello"}
    finally:
        AgentContext.remove(ctx.id)


async def _async_noop():
    return None


def test_finalization_covers_rows_from_a_retried_attempt():
    """A retried attempt must not leave a dangling "Calling LLM..." row behind.

    ``_turn_log_start`` is captured once per monologue; an attempt that failed
    before the retry starts would otherwise sit outside the cleanup window and
    keep the WebUI on a phantom working step after the turn ended.
    """
    from agent import AgentContext
    from initialize import initialize_agent

    ctx = AgentContext(config=initialize_agent(), id="retry-cleanup", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        agent = ctx.get_agent()
        previous_turn = ctx.log.log(type="agent", heading="A0: Reasoning...", content="")
        agent._turn_log_start = len(ctx.log.logs)
        failed_attempt = ctx.log.log(type="agent", heading="A0: Calling LLM...", content="")
        current = ctx.log.log(type="agent", heading="A0: Calling LLM...", content="")
        agent.loop_data.params_temporary["log_item_generating"] = current

        agent._finalize_generating_step("ok")

        assert failed_attempt.heading != "A0: Calling LLM..."
        assert current.heading == "A0: Done"
        assert previous_turn.heading == "A0: Reasoning..."
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
async def test_response_survives_a_log_guid_change():
    """A compaction/reset mid-turn must not swallow the answer.

    ``LogItem.update`` no-ops once ``log.guid`` changes, so a bubble created
    before the reset would silently drop the text and leave an empty
    "Responded" step — the exact symptom seen in a live chat.
    """
    from types import SimpleNamespace

    from helpers.log import Log
    from helpers.tool import Response
    from tools.response import ResponseTool

    log = Log()
    ctx = SimpleNamespace(log=log, id="guid-change")
    agent = SimpleNamespace(context=ctx, agent_name="A0")
    loop = SimpleNamespace(params_persistent={}, params_temporary={})
    loop.params_temporary["log_item_generating"] = log.log(
        type="agent", heading="A0: Calling LLM..."
    )

    tool = ResponseTool(agent, "response", None, {}, "", loop)
    await tool.after_execution(Response(message="old bubble", break_loop=True))

    # Simulate an in-turn compaction/reset: new guid, cleared items, slot kept.
    log.reset()
    loop.params_temporary["log_item_generating"] = log.log(
        type="agent", heading="A0: Calling LLM..."
    )

    await tool.after_execution(Response(message="answer after reset", break_loop=True))

    bubbles = [item for item in log.logs if item.type == "response"]
    assert bubbles, "no answer bubble after a log reset"
    assert bubbles[-1].content == "answer after reset"

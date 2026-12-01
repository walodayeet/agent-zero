from types import SimpleNamespace

import pytest

from helpers.llm_result import LLMResult


def _make_agent():
    from agent import Agent, AgentContextType

    agent = object.__new__(Agent)
    agent.data = {}
    context = SimpleNamespace(id="test_ctx", type=AgentContextType.USER)
    context.data = {}
    context.get_data = lambda k, r=True: context.data.get(k)
    context.set_data = lambda k, v: context.data.update({k: v})
    agent.context = context
    agent.config = SimpleNamespace(profile="default")
    agent.get_data = lambda k, r=True: agent.data.get(k)
    agent.set_data = lambda k, v: agent.data.update({k: v})
    agent._responses_state_for_model = lambda m: None
    return agent


def _model(captured):
    async def unified_turn(**kwargs):
        captured.update(kwargs)
        return LLMResult(response="ok")

    return SimpleNamespace(
        kwargs={"a0_api_mode": "chat"},
        unified_turn=unified_turn,
        _convert_messages=lambda msgs, **kw: [],
    )


@pytest.mark.asyncio
async def test_native_tools_off_by_default(monkeypatch):
    monkeypatch.delenv("A0_NATIVE_TOOLS", raising=False)
    agent = _make_agent()
    captured = {}
    agent.get_chat_model = lambda: _model(captured)
    agent.loop_data = SimpleNamespace(params_temporary={})

    await agent._call_chat_model_turn(messages=[])
    assert "tools" not in captured
    assert "tool_choice" not in captured
    assert "a0_native_tools_prompt" not in captured
    assert agent._native_chat_tools is False


@pytest.mark.asyncio
async def test_native_tools_on_sends_schemas_and_native_protocol(monkeypatch):
    monkeypatch.setenv("A0_NATIVE_TOOLS", "1")
    monkeypatch.setenv("A0_NATIVE_PARALLEL", "1")
    agent = _make_agent()
    captured = {}
    agent.get_chat_model = lambda: _model(captured)
    agent.loop_data = SimpleNamespace(params_temporary={})

    import agent as agent_module

    monkeypatch.setattr(
        agent_module,
        "build_responses_function_tools",
        lambda _agent: ([{"type": "function", "name": "t", "parameters": {}}], {"t": "t"}),
    )

    await agent._call_chat_model_turn(messages=[])
    assert captured["tools"] == [{"type": "function", "function": {"name": "t", "description": "", "parameters": {}}}]
    assert captured["tool_choice"] == "auto"
    assert captured["parallel_tool_calls"] is True
    assert captured["a0_native_tools_prompt"] is True
    assert agent._native_chat_tools is True


@pytest.mark.asyncio
async def test_native_parallel_can_be_disabled(monkeypatch):
    monkeypatch.setenv("A0_NATIVE_TOOLS", "1")
    monkeypatch.setenv("A0_NATIVE_PARALLEL", "0")
    agent = _make_agent()
    captured = {}
    agent.get_chat_model = lambda: _model(captured)
    agent.loop_data = SimpleNamespace(params_temporary={})

    import agent as agent_module

    monkeypatch.setattr(
        agent_module,
        "build_responses_function_tools",
        lambda _agent: ([{"type": "function", "name": "t", "parameters": {}}], {"t": "t"}),
    )

    await agent._call_chat_model_turn(messages=[])
    assert "parallel_tool_calls" not in captured


@pytest.mark.asyncio
async def test_native_plain_text_answer_dispatches_through_response_tool(monkeypatch):
    agent = _make_agent()
    agent._native_chat_tools = True
    agent.loop_data = SimpleNamespace(params_temporary={}, current_tool=None)
    executed = []

    async def execute(tool_name, tool_args, message):
        executed.append((tool_name, tool_args))
        return tool_args.get("text")

    async def log_builtin(_res):
        return None

    agent._execute_tool_request = execute
    agent._log_response_builtin_items = log_builtin

    result = await agent.process_llm_result_tools(
        LLMResult(response="Hi! What do you need?", mode="chat_completions")
    )
    assert executed == [("response", {"text": "Hi! What do you need?"})]
    assert result == "Hi! What do you need?"


def test_compact_tool_description_keeps_summary_and_drops_the_doc_body():
    import agent as agent_mod

    doc = "### code_execution_tool\nrun terminal, python, or nodejs commands\nargs:\n- `runtime`: ...\n" + "filler line\n" * 50
    compact = agent_mod._compact_tool_description(doc, has_parameters=True)
    assert compact.startswith("run terminal, python, or nodejs commands")
    assert "args:" in compact
    assert len(compact) <= agent_mod._NATIVE_TOOL_DESC_CHARS
    assert "filler line" not in compact


def test_compact_tool_description_keeps_full_doc_when_schema_has_no_properties():
    """Prose is the only arg reference for permissive-schema tools; never cut it."""
    import agent as agent_mod

    doc = "### office_artifact\ncreate/read/edit Office artifacts\nactions: create open read\nmore detail\n"
    assert agent_mod._compact_tool_description(doc, has_parameters=False) == doc.strip()


def test_compact_tool_description_keeps_non_heading_first_line():
    import agent as agent_mod

    mcp_doc = "Query the local database with SQL.\nargs: query, limit\nlong tail\n" + "detail\n" * 40
    compact = agent_mod._compact_tool_description(mcp_doc, has_parameters=True)
    assert compact.startswith("Query the local database with SQL.")


def test_compact_description_cuts_size_at_scale(monkeypatch):
    """The full doc block is what made native requests huge; the cut must hold."""
    import agent as agent_mod

    long_doc = "### tool\npurpose line here\nargs: x\n" + ("detail line\n" * 200)
    assert len(agent_mod._compact_tool_description(long_doc)) < 300

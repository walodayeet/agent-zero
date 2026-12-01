import pytest

import agent as agent_module
from agent import Agent, LoopData
from helpers import turn_journal
from helpers.tool import Response


class _FakeTool:
    def __init__(self, agent, name, **kwargs):
        self.agent = agent
        self.name = name
        self.args = kwargs.get("args") or {}
        self.fail = kwargs.get("fail", False)

    async def before_execution(self, **_kwargs):
        return None

    async def execute(self, **_kwargs):
        if self.fail:
            raise RuntimeError("tool blew up")
        return Response(message="tool output", break_loop=False)

    async def after_execution(self, response, **_kwargs):
        self.agent.last_tool_response = response

    def set_progress(self, _progress):
        return None


def _agent(events, *, fail=False):
    agent = object.__new__(Agent)
    agent.loop_data = LoopData()
    agent.last_tool_response = None
    agent.agent_name = "A0"
    agent.hist_add_warning = lambda text: type("M", (), {"id": "w"})()

    def get_tool(name, method=None, args=None, message="", loop_data=None, **kwargs):
        return _FakeTool(agent, name, args=args, fail=fail)

    agent.get_tool = get_tool

    async def handle_intervention(progress=""):
        return None

    agent.handle_intervention = handle_intervention
    agent._journal_ctx = lambda: "ctx"
    return agent


@pytest.fixture(autouse=True)
def _capture_journal(monkeypatch):
    events = []

    def append(context_id, event, **fields):
        events.append((event, fields))

    monkeypatch.setattr(turn_journal, "append", append)


@pytest.mark.asyncio
async def test_text_protocol_tool_call_emits_tool_span(monkeypatch):
    events = []
    monkeypatch.setattr(turn_journal, "append", lambda _c, e, **f: events.append((e, f)))
    tool = _agent(events)
    tool.fail = False
    monkeypatch.setattr(tool, "get_tool", lambda name, **kw: _FakeTool(tool, name, args=kw.get("args")))

    async def no_extensions(*_args, **_kwargs):
        return None

    monkeypatch.setattr(agent_module.extension, "call_extensions_async", no_extensions)
    message = '{"tool_name":"code_execution_tool","tool_args":{"runtime":"terminal","code":"echo hi"}}'
    await Agent.process_tools(tool, message)

    kinds = [event for event, _fields in events]
    assert kinds == ["tool_start", "tool_end"]
    assert events[0][1]["tool"] == "code_execution_tool"
    assert events[1][1]["tool"] == "code_execution_tool"
    assert events[1][1]["error"] is False
    assert events[1][1]["duration_s"] >= 0
    assert tool.last_tool_response.message == "tool output"


@pytest.mark.asyncio
async def test_failing_text_tool_call_marks_the_span_as_error(monkeypatch):
    events = []
    monkeypatch.setattr(turn_journal, "append", lambda _c, e, **f: events.append((e, f)))
    tool = _agent(events)
    monkeypatch.setattr(
        tool, "get_tool", lambda name, **kw: _FakeTool(tool, name, args=kw.get("args"), fail=True)
    )

    async def no_extensions(*_args, **_kwargs):
        return None

    monkeypatch.setattr(agent_module.extension, "call_extensions_async", no_extensions)
    message = '{"tool_name":"search_engine","tool_args":{"query":"x"}}'
    with pytest.raises(RuntimeError, match="tool blew up"):
        await Agent.process_tools(tool, message)

    kinds = [event for event, _fields in events]
    assert kinds == ["tool_start", "tool_end"]
    assert events[1][1]["error"] is True

import asyncio
import pytest

from agent import Agent, AgentConfig, AgentContext
from helpers.errors import RepairableException
from helpers.tool import Response


class BrokenRepairableTool:
    def __init__(self, agent):
        self.agent = agent

    async def execute(self, **kwargs):
        raise RepairableException("Missing required argument 'file_path'")

    async def before_execution(self, **kwargs):
        pass

    async def after_execution(self, response):
        pass


class SuccessfulTool:
    def __init__(self, agent):
        self.agent = agent

    async def execute(self, **kwargs):
        return Response(message="Success output", break_loop=False)

    async def before_execution(self, **kwargs):
        pass

    async def after_execution(self, response):
        pass


@pytest.mark.asyncio
async def test_batch_tool_execution_catches_repairable_exception(isolated_chat_storage, monkeypatch):
    """Parallel tool execution converts RepairableException to tool error response without aborting sibling tools."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)
    agent.loop_data = type("LoopData", (), {"current_tool": None, "params_temporary": {}, "iteration": 0})()

    calls = [
        {"tool_name": "broken_tool", "tool_args": {}, "message": ""},
        {"tool_name": "ok_tool", "tool_args": {}, "message": ""},
    ]

    tools = [BrokenRepairableTool(agent), SuccessfulTool(agent)]

    captured_errors = []

    async def mock_call_extensions_async(point, agent=None, **kwargs):
        if point == "tool_execute_error":
            captured_errors.append(kwargs)

    monkeypatch.setattr("helpers.extension.call_extensions_async", mock_call_extensions_async)

    # Execute batch
    res = await agent._execute_tool_request_batch(calls, prepared_tools=tools)

    # Should not raise an exception, returns None (no break_loop response)
    assert res is None

    # Error hook was called with repairable=True
    assert len(captured_errors) == 1
    assert captured_errors[0]["tool_name"] == "broken_tool"
    assert captured_errors[0]["repairable"] is True

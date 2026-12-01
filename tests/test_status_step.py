import asyncio
import pytest

from agent import Agent, AgentConfig, AgentContext
from helpers.status_step import (
    StatusStep,
    finalize_status_steps_for_agent,
    finalize_status_steps_for_context,
)


def test_status_step_lifecycle_complete(isolated_chat_storage):
    """StatusStep initializes in-progress and completes with kvps.finished=True."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    step = agent.status_step(
        heading="Scanning workspace...",
        content="Inspecting 10 files",
        type="util",
    )

    assert step.item is not None
    assert step.is_finished is False
    assert step.item.kvps.get("finished") is False
    assert step.item.heading == "Scanning workspace..."
    assert step.item.content == "Inspecting 10 files"
    assert step.item.type == "util"

    step.update(content="Inspecting 50 files")
    assert step.item.content == "Inspecting 50 files"
    assert step.item.kvps.get("finished") is False

    step.complete(heading="Scan finished", content="Scanned 50 files successfully")
    assert step.is_finished is True
    assert step.item.kvps.get("finished") is True
    assert step.item.kvps.get("status") == "completed"
    assert step.item.heading == "Scan finished"

    # Late update after completion is ignored
    step.update(content="Late content")
    assert step.item.content == "Scanned 50 files successfully"


def test_status_step_terminal_fields_immutable(isolated_chat_storage):
    """Terminal status and finished fields cannot be overridden by caller kvps or kwargs."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    step = agent.status_step(heading="Job")
    # In-flight update cannot set finished=True
    step.update(kvps={"finished": True})
    assert step.item.kvps["finished"] is False

    # complete() cannot be overridden to finished=False or status='running'
    step.complete(kvps={"finished": False, "status": "running"})
    assert step.item.kvps["finished"] is True
    assert step.item.kvps["status"] == "completed"

    # fail() cannot be overridden to finished=False or status='success'
    step2 = agent.status_step(heading="Job 2")
    step2.fail(error="err", kvps={"finished": False, "status": "ok"})
    assert step2.item.kvps["finished"] is True
    assert step2.item.kvps["status"] == "failed"


def test_status_step_turn_binding(isolated_chat_storage):
    """StatusStep bound to an active turn suppresses updates once a new turn begins."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    # Simulate Turn 1
    agent._turn_started = 100.0
    agent._turn_active = True
    agent.loop_data = object()

    step = agent.status_step(heading="Turn 1 background job")
    assert step.item is not None
    step.update(content="progress on Turn 1")
    assert step.item.content == "progress on Turn 1"

    # Simulate transition to Turn 2
    agent._turn_started = 200.0
    agent.loop_data = object()

    # Late update from Turn 1 background task is suppressed
    step.update(content="late update from Turn 1 task")
    assert step.item.content == "progress on Turn 1"

    # Late complete from Turn 1 is suppressed
    step.complete(content="late complete from Turn 1 task")
    assert step.item.content == "progress on Turn 1"


def test_status_step_host_lifecycle_auto_finalization(isolated_chat_storage):
    """Unmanaged StatusStep created without context manager is auto-finalized by host turn lifecycle."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    agent._turn_started = 100.0
    agent._turn_active = True
    agent.loop_data = object()

    # Step started without with-statement
    step = agent.status_step(heading="Background diagnostic")
    assert step.is_finished is False
    assert step.item.kvps["finished"] is False

    # Host turn terminates with stopped status
    finalize_status_steps_for_agent(agent, status="stopped")

    assert step.is_finished is True
    assert step.is_cancelled is True
    assert step.item.kvps["finished"] is True
    assert step.item.kvps["status"] == "cancelled"
    assert "Cancelled" in step.item.heading


def test_context_status_step_not_finalized_by_agent_turn(isolated_chat_storage):
    """Context-level steps (context.status_step) are not prematurely finalized when an agent finishes a turn."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    # Create a context-level background step (e.g., long-running backup)
    ctx_step = context.status_step(heading="Background backup", bind_to_turn=False)
    assert ctx_step.agent is None
    assert ctx_step.is_finished is False

    # Agent runs and finishes a turn
    agent._turn_started = 100.0
    agent._turn_active = True
    agent_step = agent.status_step(heading="Agent turn task")

    finalize_status_steps_for_agent(agent, status="ok")

    # Agent step should be finalized, context step should remain active
    assert agent_step.is_finished is True
    assert ctx_step.is_finished is False
    assert ctx_step.item.kvps["finished"] is False

    # Context step can continue updating and complete on its own
    ctx_step.update(content="Backup 80% done")
    assert ctx_step.item.content == "Backup 80% done"
    ctx_step.complete()
    assert ctx_step.is_finished is True
    assert ctx_step.item.kvps["finished"] is True


def test_status_step_context_reset_auto_finalization(isolated_chat_storage):
    """StatusStep is auto-finalized when context is reset."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    step = agent.status_step(heading="Indexing memory")
    assert step.is_finished is False

    finalize_status_steps_for_context(context, status="stopped")

    assert step.is_finished is True
    assert step.item.kvps["finished"] is True
    assert step.item.kvps["status"] == "cancelled"


def test_status_step_context_removal(isolated_chat_storage):
    """StatusStep suppresses mutations if the context has been removed from AgentContext."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    step = agent.status_step(heading="Context bound job")
    assert step.item is not None

    # Remove context from AgentContext
    AgentContext.remove(context.id)

    step.update(content="update after context removed")
    assert step.item.content == ""


def test_status_step_context_manager_sync(isolated_chat_storage):
    """Synchronous context manager completes on clean exit and fails on exception."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    with agent.status_step(heading="Processing data") as step:
        step.update(content="halfway")
        assert step.is_finished is False

    assert step.is_finished is True
    assert step.item.kvps.get("finished") is True
    assert step.item.kvps.get("status") == "completed"

    # On exception
    with pytest.raises(ValueError, match="boom"):
        with agent.status_step(heading="Risky job") as fail_step:
            raise ValueError("boom")

    assert fail_step.is_finished is True
    assert fail_step.item.kvps.get("finished") is True
    assert fail_step.item.kvps.get("status") == "failed"
    assert "boom" in fail_step.item.kvps.get("error", "")


@pytest.mark.asyncio
async def test_status_step_context_manager_async(isolated_chat_storage):
    """Asynchronous context manager supports async with and cancellation."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    async with agent.status_step(heading="Async operation") as step:
        await asyncio.sleep(0.001)
        step.update(content="done sleeping")

    assert step.is_finished is True
    assert step.item.kvps.get("finished") is True

    # Cancellation test
    with pytest.raises(asyncio.CancelledError):
        async with agent.status_step(heading="Cancelled job") as cancel_step:
            raise asyncio.CancelledError()

    assert cancel_step.is_finished is True
    assert cancel_step.is_cancelled is True
    assert cancel_step.item.kvps.get("finished") is True
    assert cancel_step.item.kvps.get("status") == "cancelled"


def test_status_step_late_write_suppression_on_log_reset(isolated_chat_storage):
    """StatusStep suppresses late writes when context log GUID changes (e.g. after reset)."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    step = agent.status_step(heading="Long running background task")
    assert step.item is not None

    # Simulate chat reset / new topic with a new log GUID
    context.log.guid = "new-guid-after-reset"

    # Late update should no-op and not mutate or throw
    step.update(content="Late update after reset")
    assert step.item.content == ""

    # Late complete should no-op
    step.complete(content="Late complete after reset")
    assert step.item.content == ""

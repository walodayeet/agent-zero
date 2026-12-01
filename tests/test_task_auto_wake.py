import asyncio
from types import SimpleNamespace
import pytest
from helpers import task_runtime
from helpers.parallel_tools import ParallelJob

@pytest.mark.asyncio
async def test_finish_task_wakes_idle_context_automatically():
    messages_sent = []

    class FakeContext:
        id = "ctx_test"
        def is_running(self):
            return False
        def communicate(self, msg):
            messages_sent.append(msg)
            return None

    class FakeAgent:
        context = FakeContext()
        def read_prompt(self, name):
            return f"Prompt:{name}"

    job = ParallelJob(
        id="task-12345678",
        parent_context_id="ctx_test",
        index=0,
        tool_name="code_execution_tool",
        tool_args={},
        kind="terminal",
        parent_agent=FakeAgent(),
    )

    task_runtime.finish_task(job, "success", result="All tasks completed successfully")
    assert len(messages_sent) == 1
    assert "task-12345678" in messages_sent[0].system_message[0]
    assert "finished" in messages_sent[0].system_message[0]


@pytest.mark.asyncio
async def test_finish_task_does_not_wake_for_cancelled_tasks():
    messages_sent = []

    class FakeContext:
        id = "ctx_test"
        def is_running(self):
            return False
        def communicate(self, msg):
            messages_sent.append(msg)

    class FakeAgent:
        context = FakeContext()
        def read_prompt(self, name):
            return name

    job = ParallelJob(
        id="task-87654321",
        parent_context_id="ctx_test",
        index=0,
        tool_name="code_execution_tool",
        tool_args={},
        kind="terminal",
        parent_agent=FakeAgent(),
    )
    task_runtime.finish_task(job, "cancelled", error="Task was cancelled.")
    assert messages_sent == []


@pytest.mark.asyncio
async def test_task_finishing_during_a_running_turn_is_queued_then_flushed():
    """A wake landing mid-turn must not be lost; the turn-end hook delivers it."""
    messages_sent = []

    class FakeContext:
        id = "ctx_busy"
        running = True
        data = {}

        def is_running(self):
            return self.running

        def get_data(self, key):
            return self.data.get(key)

        def set_data(self, key, value):
            self.data[key] = value

        def communicate(self, msg):
            messages_sent.append(msg)

    class FakeAgent:
        context = FakeContext()

    job = ParallelJob(
        id="task-queued01",
        parent_context_id="ctx_busy",
        index=0,
        tool_name="code_execution_tool",
        tool_args={},
        kind="terminal",
        parent_agent=FakeAgent(),
    )

    task_runtime.finish_task(job, "success", result="done")
    assert messages_sent == []
    assert FakeAgent.context.data[task_runtime.PENDING_WAKES_KEY] == ["task-queued01"]

    # Still busy: nothing is delivered yet.
    assert await task_runtime.flush_pending_wakes(FakeAgent.context) is False
    assert messages_sent == []

    # Turn ends; the flush delivers exactly one wake listing the task.
    FakeAgent.context.running = False
    assert await task_runtime.flush_pending_wakes(FakeAgent.context) is True
    assert len(messages_sent) == 1
    assert "task-queued01" in messages_sent[0].system_message[0]
    assert FakeAgent.context.data[task_runtime.PENDING_WAKES_KEY] == []


@pytest.mark.asyncio
async def test_cancelled_task_is_never_queued():
    class FakeContext:
        id = "ctx_busy"
        running = True
        data = {}

        def is_running(self):
            return self.running

        def get_data(self, key):
            return self.data.get(key)

        def set_data(self, key, value):
            self.data[key] = value

        def communicate(self, msg):
            raise AssertionError("cancelled tasks must not wake")

    class FakeAgent:
        context = FakeContext()

    job = ParallelJob(
        id="task-cancel01",
        parent_context_id="ctx_busy",
        index=0,
        tool_name="code_execution_tool",
        tool_args={},
        kind="terminal",
        parent_agent=FakeAgent(),
    )
    task_runtime.finish_task(job, "cancelled", error="cancelled")
    assert FakeAgent.context.data == {}


def test_subordinate_context_flushes_its_own_pending_wakes(monkeypatch):
    """The turn-end flush must run for A1+ contexts, not only agent0."""
    import asyncio
    from types import SimpleNamespace
    from extensions.python.process_chain_end._55_flush_pending_task_wakes import (
        FlushPendingTaskWakes,
    )

    messages = []

    class Ctx:
        id = "child_ctx"
        data = {"_pending_task_wakes": ["task-child01"]}
        running = True

        def get_data(self, key):
            return self.data.get(key)

        def set_data(self, key, value):
            self.data[key] = value

        def is_running(self):
            return self.running

        def communicate(self, msg):
            messages.append(msg)

    ctx = Ctx()
    agent = SimpleNamespace(number=1, context=ctx)
    ext = FlushPendingTaskWakes(agent=agent)

    async def scenario():
        await ext.execute()
        # Let the delayed flush observe idleness after the turn unwinds.
        ctx.running = False
        for _ in range(20):
            await asyncio.sleep(0.02)
            if messages:
                break

    asyncio.run(scenario())
    assert len(messages) == 1
    assert "task-child01" in messages[0].system_message[0]
    assert ctx.data["_pending_task_wakes"] == []


@pytest.mark.asyncio
async def test_wake_chain_is_bounded():
    """Each wake can spawn more background work; the chain must not run forever."""
    messages = []

    class Ctx:
        id = "ctx_chain"
        data = {}

        def get_data(self, key):
            return self.data.get(key)

        def set_data(self, key, value):
            self.data[key] = value

        def is_running(self):
            return False

        def communicate(self, msg):
            messages.append(msg)

    ctx = Ctx()
    for index in range(task_runtime.MAX_WAKE_CHAIN + 3):
        task_runtime._wake_for_tasks(ctx, [f"task-chain{index}"])
    assert len(messages) == task_runtime.MAX_WAKE_CHAIN

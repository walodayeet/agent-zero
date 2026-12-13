import asyncio
from types import SimpleNamespace
import pytest
from helpers import task_runtime
from helpers.parallel_tools import ParallelJob

def test_concurrent_wake_updates_preserve_both_completions():
    import threading

    class Context:
        def __init__(self):
            self.data = {}
            self.first_read = threading.Event()
            self.release = threading.Event()
            self.reads = 0
        def get_data(self, key):
            value = self.data.get(key)
            if key == task_runtime.PENDING_WAKES_KEY:
                self.reads += 1
                if self.reads == 1:
                    self.first_read.set()
                    assert self.release.wait(2)
            return value
        def set_data(self, key, value):
            self.data[key] = value

    ctx = Context()
    first = threading.Thread(target=task_runtime._queue_pending_wake, args=(ctx, "first"))
    second = threading.Thread(target=task_runtime._queue_pending_wake, args=(ctx, "second"))
    first.start()
    assert ctx.first_read.wait(2)
    second.start()
    second.join(0.1)
    ctx.release.set()
    first.join(2)
    second.join(2)
    assert not first.is_alive() and not second.is_alive()
    assert set(ctx.data[task_runtime.PENDING_WAKES_KEY]) == {"first", "second"}


@pytest.mark.asyncio
async def test_simultaneous_completions_preserve_user_intervention():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from agent import AgentContext

    ctx = object.__new__(AgentContext)
    ctx.id = "synthetic-wake-race"
    ctx.data = {}
    ctx.task = None
    ctx.paused = False
    ctx._turn_token = None
    ctx.agent0 = SimpleNamespace(data={}, intervention=None)
    ctx.get_agent = lambda: ctx.agent0
    ctx.communicate = lambda msg, **kw: AgentContext.communicate.__wrapped__(ctx, msg, **kw)
    starts = []

    class Active:
        def is_alive(self):
            return True
        def add_done_callback(self, callback):
            pass

    ctx.run_task = lambda _fn, _agent, msg: (starts.append(msg), Active())[1]
    barrier = Barrier(3)
    jobs = [task_runtime.register_task(
        ctx, tool_name="fixture", task_id=name, parent_agent=SimpleNamespace(context=ctx)
    ) for name in ("first", "second", "third")]

    def finish(job):
        barrier.wait(timeout=3)
        task_runtime.finish_task(job, "success", result=job.id)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(finish, job) for job in jobs]
        for future in futures:
            future.result(timeout=5)

    assert len(starts) == 1
    assert ctx.agent0.intervention is None
    assert len(ctx.get_data(task_runtime.PENDING_WAKES_KEY)) == 2
    assert ctx.get_data(task_runtime.WAKE_CHAIN_KEY)["count"] == 1
    user = object()
    ctx.communicate(user)
    assert ctx.agent0.intervention is user
    task_runtime.suppress_wakes(ctx)
    task_runtime.clear_pending_wakes(ctx)
    assert await task_runtime.flush_pending_wakes(ctx) is False
    assert ctx.agent0.intervention is user


@pytest.mark.asyncio
async def test_user_arrives_between_idle_check_and_wake_send():
    from agent import AgentContext

    ctx = object.__new__(AgentContext)
    ctx.id = "synthetic-user-race"
    ctx.data = {}
    ctx.task = None
    ctx.paused = False
    ctx._turn_token = None
    ctx.agent0 = SimpleNamespace(data={}, intervention=None)
    ctx.get_agent = lambda: ctx.agent0

    class Active:
        def is_alive(self):
            return True
        def add_done_callback(self, callback):
            pass

    ctx.run_task = lambda *_args: Active()
    user, intervention = object(), object()

    def communicate(msg, **kwargs):
        if kwargs.get("only_if_idle"):
            AgentContext.communicate.__wrapped__(ctx, user)
            AgentContext.communicate.__wrapped__(ctx, intervention)
        return AgentContext.communicate.__wrapped__(ctx, msg, **kwargs)

    ctx.communicate = communicate
    job = task_runtime.register_task(
        ctx, tool_name="fixture", task_id="raced", parent_agent=SimpleNamespace(context=ctx)
    )
    task_runtime.finish_task(job, "success", result="result")
    assert ctx.agent0.intervention is intervention
    assert ctx.get_data(task_runtime.PENDING_WAKES_KEY) == ["raced"]
    assert not ctx.get_data(task_runtime.WAKE_CHAIN_KEY)


@pytest.mark.asyncio
async def test_duplicate_completion_and_busy_collect_do_not_wake():
    class Context:
        id = "busy"
        def __init__(self):
            self.data = {}
            self.log = SimpleNamespace(log=lambda **kwargs: None)
        def get_data(self, key, **kwargs):
            return self.data.get(key)
        def set_data(self, key, value, **kwargs):
            self.data[key] = value
        def is_running(self):
            return True
        def communicate(self, msg, *, only_if_idle=False):
            raise AssertionError("busy context must not wake")

    ctx = Context()
    agent = SimpleNamespace(context=ctx)
    job = task_runtime.register_task(ctx, tool_name="search_engine", parent_agent=agent)
    task_runtime.finish_task(job, "success", result="result")
    task_runtime.finish_task(job, "success", result="duplicate")
    assert ctx.data[task_runtime.PENDING_WAKES_KEY] == [job.id]
    assert (await task_runtime.collect_tasks(agent, [job.id]))[0]["result"] == "result"
    assert ctx.data[task_runtime.PENDING_WAKES_KEY] == []


def test_active_wake_count_tracks_completion_without_creating_job_store():
    class Task:
        callback = None
        def add_done_callback(self, callback):
            self.callback = callback

    class Context:
        def __init__(self):
            self.data = {}
            self.task = Task()
        def get_data(self, key):
            return self.data.get(key)
        def set_data(self, key, value):
            self.data[key] = value
        def communicate(self, msg, *, only_if_idle=False):
            assert task_runtime.parallel_work_counts(self)["active_completion_wakes"] == 1
            return self.task

    ctx = Context()
    assert task_runtime.parallel_work_counts(ctx) == {
        "active_background_jobs": 0, "pending_completion_wakes": 0,
        "active_completion_wakes": 0,
    }
    assert task_runtime._wake_for_tasks(ctx, ["task-one"])
    assert task_runtime.parallel_work_counts(ctx)["active_completion_wakes"] == 1
    ctx.task.callback(None)
    assert task_runtime.parallel_work_counts(ctx)["active_completion_wakes"] == 0
    assert "_parallel_jobs" not in ctx.data


@pytest.mark.asyncio
async def test_finish_task_wakes_idle_context_automatically():
    messages_sent = []

    class FakeContext:
        id = "ctx_test"
        def is_running(self):
            return False
        def communicate(self, msg, *, only_if_idle=False):
            messages_sent.append(msg)
            return True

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
        def communicate(self, msg, *, only_if_idle=False):
            messages_sent.append(msg)
            return True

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

        def communicate(self, msg, *, only_if_idle=False):
            messages_sent.append(msg)
            return True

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

        def communicate(self, msg, *, only_if_idle=False):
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

        def communicate(self, msg, *, only_if_idle=False):
            messages.append(msg)
            return True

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

        def communicate(self, msg, *, only_if_idle=False):
            messages.append(msg)
            return True

    ctx = Ctx()
    for index in range(task_runtime.MAX_WAKE_CHAIN + 3):
        task_runtime._wake_for_tasks(ctx, [f"task-chain{index}"])
    assert len(messages) == task_runtime.MAX_WAKE_CHAIN

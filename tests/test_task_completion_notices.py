import asyncio

import pytest

from helpers import parallel_tools


class _FakeLog:
    def __init__(self):
        self.entries = []

    def log(self, **kwargs):
        self.entries.append(kwargs)
        return object()


def _agent():
    from types import SimpleNamespace

    log = _FakeLog()

    class _Context:
        id = "ctx"
        data = {}

        def __init__(self):
            self.log = log

        def get_data(self, key, recursive=True):
            return self.data.get(key)

        def set_data(self, key, value):
            self.data[key] = value

    return SimpleNamespace(context=_Context(), log=log)


def _job(agent, state="success", **kwargs):
    job = parallel_tools.ParallelJob(
        id=kwargs.pop("id", "task-aaaaaaaa"),
        parent_context_id=agent.context.id,
        index=0,
        tool_name="code_execution_tool",
        tool_args={},
        kind="terminal",
        **kwargs,
    )
    job.state = state
    job.started_at = job.created_at
    parallel_tools._jobs_for_context(agent.context)[job.id] = job
    return job


@pytest.mark.asyncio
async def test_finished_job_is_announced_once_without_consuming_it():
    agent = _agent()
    job = _job(agent, "success", result="full output")

    await parallel_tools.refresh_parallel_jobs(agent)
    await parallel_tools.refresh_parallel_jobs(agent)

    assert len(agent.log.entries) == 1
    entry = agent.log.entries[0]
    assert job.id in entry["heading"]
    assert "success" in entry["heading"]
    assert job.id in entry["content"]
    # The result is untouched and still collectable exactly once.
    assert job.result == "full output"
    assert parallel_tools._jobs_for_context(agent.context)[job.id] is job

    collected = await parallel_tools.collect_parallel_jobs(agent, [job.id])
    assert collected is None
    assert job.id not in parallel_tools._jobs_for_context(agent.context)


@pytest.mark.asyncio
async def test_cancelled_jobs_are_not_announced():
    agent = _agent()
    _job(agent, "cancelled")
    await parallel_tools.refresh_parallel_jobs(agent)
    assert agent.log.entries == []


@pytest.mark.asyncio
async def test_announcement_failure_never_breaks_refresh():
    agent = _agent()

    def boom(**_kwargs):
        raise RuntimeError("log closed")

    agent.context.log.log = boom
    job = _job(agent, "success", result="x")
    await parallel_tools.refresh_parallel_jobs(agent)
    assert job.announced is True


@pytest.mark.asyncio
async def test_completion_notice_does_not_start_a_model_turn(monkeypatch):
    agent = _agent()

    async def never_called(*_args, **_kwargs):
        raise AssertionError("completion notices must not call the model")

    agent.call_chat_model = never_called
    job = _job(agent, "success", result="x")
    await parallel_tools.refresh_parallel_jobs(agent)
    assert asyncio.get_running_loop().is_running()
    assert job.announced is True


@pytest.mark.asyncio
async def test_awaited_job_is_not_announced_because_results_were_delivered():
    agent = _agent()
    job = _job(agent, "success", result="done")

    snapshots = await parallel_tools.await_parallel_jobs(agent, [job.id], timeout=1, collect=False)

    assert snapshots and snapshots[0]["job_id"] == job.id
    assert job.delivered is True
    assert agent.log.entries == []  # no "collect it" row for work already returned


@pytest.mark.asyncio
async def test_task_await_does_not_tell_the_agent_to_collect():
    from helpers import task_runtime

    agent = _agent()
    job = _job(agent, "success", result="done")
    store = task_runtime._store(agent)
    store[job.id] = job

    snapshots = await task_runtime.await_tasks(agent, [job.id], timeout=1, collect=False)

    assert snapshots and snapshots[0]["task_id"] == job.id
    assert job.delivered is True
    assert agent.log.entries == []

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import parallel_tools, task_runtime


class _FakeLogItem:
    def __init__(self) -> None:
        self.content = ""
        self.heading = ""

    def update(self, content=None, heading=None, **kwargs):
        if content is not None:
            self.content = content
        if heading is not None:
            self.heading = heading


class _FakeLog:
    def __init__(self) -> None:
        self.items = []

    def log(self, *args, **kwargs):
        item = _FakeLogItem()
        self.items.append(item)
        return item


class _FakeContext:
    def __init__(self, ctx_id: str = "ctx") -> None:
        self.id = ctx_id
        self.data = {}
        self.log = _FakeLog()
        self.task = None

    def get_data(self, key: str, recursive: bool = True):
        return self.data.get(key)

    def set_data(self, key: str, value, recursive: bool = True):
        self.data[key] = value


class _FakeAgent:
    def __init__(self, ctx_id: str = "ctx") -> None:
        self.context = _FakeContext(ctx_id)
        self.agent_name = "A0"
        self.number = 0


def _store(agent: _FakeAgent) -> dict:
    return parallel_tools._jobs_for_context(agent.context)


@pytest.mark.asyncio
async def test_cooperative_task_lifecycle_start_status_await_collect_once() -> None:
    agent = _FakeAgent()
    polls = {"count": 0}

    async def poller(job) -> None:
        polls["count"] += 1
        job.output = f"step {polls['count']}\n"
        if polls["count"] >= 2:
            task_runtime.finish_task(job, "success", result="ALL DONE")

    job = task_runtime.register_task(
        agent.context,
        tool_name="code_execution_tool",
        args={"runtime": "terminal", "session": 0, "code": "make"},
        kind="terminal",
        poller=poller,
    )

    assert job.id.startswith("task-")
    assert len(job.id) == len("task-") + 8
    started = json.loads(task_runtime.format_started(job))
    assert started["status"] == "started"
    assert started["task_id"] == job.id
    assert started["state"] == "running"

    status = await task_runtime.status_tasks(agent, [job.id])
    assert status[0]["state"] == "running"
    assert polls["count"] == 1
    status = await task_runtime.status_tasks(agent, [job.id])
    assert status[0]["state"] == "success"
    assert "result" not in status[0]

    snapshots = await task_runtime.await_tasks(agent, [job.id], timeout=5)
    assert snapshots[0]["state"] == "success"
    assert snapshots[0]["result"] == "ALL DONE"
    # exactly once: the delivered task is gone from the registry
    assert _store(agent) == {}
    with pytest.raises(ValueError, match="Unknown task id"):
        await task_runtime.await_tasks(agent, [job.id], timeout=1)


@pytest.mark.asyncio
async def test_await_timeout_returns_live_snapshot_and_does_not_kill() -> None:
    agent = _FakeAgent()
    cancelled = {"count": 0}

    async def poller(job) -> None:
        job.output = "still working\n"
        job.preview = "still working"

    async def canceller(job) -> None:
        cancelled["count"] += 1

    job = task_runtime.register_task(
        agent.context,
        tool_name="code_execution_tool",
        args={"runtime": "terminal"},
        kind="terminal",
        poller=poller,
        canceller=canceller,
    )

    started_at = time.monotonic()
    snapshots = await task_runtime.await_tasks(agent, [job.id], timeout=0.2)
    assert time.monotonic() - started_at >= 0.15

    assert snapshots[0]["state"] == "running"
    assert snapshots[0]["wait_timed_out"] is True
    assert snapshots[0]["preview"] == "still working"
    assert cancelled["count"] == 0
    assert job.id in _store(agent)
    assert not job.delivered

    # a timed-out task keeps running and can be awaited again
    async def finish(job) -> None:
        task_runtime.finish_task(job, "success", result="late result")

    job.poller = finish
    snapshots = await task_runtime.await_tasks(agent, [job.id], timeout=5)
    assert snapshots[0]["state"] == "success"
    assert snapshots[0]["result"] == "late result"


@pytest.mark.asyncio
async def test_cancel_calls_canceller_and_removes_task() -> None:
    agent = _FakeAgent()
    calls = {"cancel": 0}

    async def poller(job) -> None:
        return None

    async def canceller(job) -> None:
        calls["cancel"] += 1

    job = task_runtime.register_task(
        agent.context,
        tool_name="call_subordinate",
        args={"message": "long job"},
        kind="subordinate",
        poller=poller,
        canceller=canceller,
    )

    snapshots = await task_runtime.cancel_tasks(agent, job.id)
    assert calls["cancel"] == 1
    assert snapshots[0]["state"] == "cancelled"
    assert job.id not in _store(agent)


@pytest.mark.asyncio
async def test_tasks_are_isolated_per_context() -> None:
    first = _FakeAgent("ctx-a")
    second = _FakeAgent("ctx-b")

    async def poller(job) -> None:
        task_runtime.finish_task(job, "success", result="private")

    job = task_runtime.register_task(
        first.context, tool_name="code_execution_tool", kind="terminal", poller=poller
    )

    assert [snapshot["task_id"] for snapshot in await task_runtime.list_tasks(first)] == [
        job.id
    ]
    assert await task_runtime.list_tasks(second) == []
    with pytest.raises(ValueError, match="Unknown task id"):
        await task_runtime.status_tasks(second, [job.id])
    with pytest.raises(ValueError, match="Unknown task id"):
        await task_runtime.await_tasks(second, [job.id], timeout=1)


@pytest.mark.asyncio
async def test_large_result_is_offloaded_to_result_file(monkeypatch, tmp_path) -> None:
    agent = _FakeAgent()
    big = "x" * (task_runtime.OFFLOAD_THRESHOLD + 500)
    path = tmp_path / "task-big.txt"
    monkeypatch.setattr(task_runtime, "result_file_path", lambda task_id: str(path))

    async def poller(job) -> None:
        task_runtime.finish_task(job, "success", result=big)

    job = task_runtime.register_task(agent.context, tool_name="code_execution_tool", poller=poller)

    snapshots = await task_runtime.await_tasks(agent, [job.id], timeout=5)
    snapshot = snapshots[0]
    assert snapshot["state"] == "success"
    assert "result" not in snapshot
    assert snapshot["result_path"] == str(path)
    assert big.startswith(snapshot["preview"][:100])
    assert len(snapshot["preview"]) < task_runtime.OFFLOAD_THRESHOLD
    assert path.read_text(encoding="utf-8") == big


@pytest.mark.asyncio
async def test_logs_returns_tail_of_running_output() -> None:
    agent = _FakeAgent()

    async def poller(job) -> None:
        job.output = "\n".join(f"line {index}" for index in range(10))

    job = task_runtime.register_task(
        agent.context, tool_name="code_execution_tool", kind="terminal", poller=poller
    )

    data = await task_runtime.logs_task(agent, job.id, tail=3)
    assert data["state"] == "running"
    assert data["truncated"] is True
    assert data["tail"] == "line 7\nline 8\nline 9"
    assert job.id in _store(agent)


@pytest.mark.asyncio
async def test_deferred_tasks_complete_through_refresh() -> None:
    class _ReadyTask:
        def __init__(self, value: str) -> None:
            self.value = value
            self.killed = 0

        def is_ready(self) -> bool:
            return True

        def is_alive(self) -> bool:
            return False

        async def result(self):
            return self.value

        def kill(self) -> None:
            self.killed += 1

    agent = _FakeAgent()
    job = task_runtime.register_task(
        agent.context,
        tool_name="call_subordinate",
        kind="subordinate",
        deferred_task=_ReadyTask("child answer"),
    )
    job.result = "child answer"
    job.state = "success"
    job.completed_at = time.time()

    snapshots = await task_runtime.collect_tasks(agent, [job.id])
    assert snapshots[0]["result"] == "child answer"
    assert job.id not in _store(agent)


def test_context_removal_cancels_running_tasks() -> None:
    agent = _FakeAgent()
    synced = {"count": 0}

    def sync_canceller(job) -> None:
        synced["count"] += 1

    task_runtime.register_task(
        agent.context,
        tool_name="code_execution_tool",
        kind="terminal",
        sync_canceller=sync_canceller,
    )

    task_runtime.cancel_context_tasks_sync(agent.context)
    assert synced["count"] == 1
    assert _store(agent) == {}


# ---------------------------------------------------------------------------
# `task` tool surface
# ---------------------------------------------------------------------------


def _make_task_tool(agent: _FakeAgent, args: dict):
    from tools.task import TaskTool

    return TaskTool(
        agent=agent,  # type: ignore[arg-type]
        name="task",
        method=None,
        args=dict(args),
        message="",
        loop_data=None,
    )


@pytest.mark.asyncio
async def test_task_tool_list_reports_empty_registry() -> None:
    tool = _make_task_tool(_FakeAgent(), {"action": "list"})
    response = await tool.execute()
    assert json.loads(response.message) == {"status": "empty", "tasks": []}


@pytest.mark.asyncio
async def test_task_tool_start_routes_wait_aware_tools_with_wait_false(monkeypatch) -> None:
    from tools import task as task_tool

    monkeypatch.setattr(task_tool, "ensure_tool_allowed", lambda agent, name: None)
    calls: list[tuple] = []

    async def fake_execute(agent, tool_name, tool_args, **kwargs):
        calls.append((tool_name, dict(tool_args)))
        return json.dumps({"status": "started", "task_id": "task-deadbeef"})

    monkeypatch.setattr(parallel_tools, "execute_tool_call", fake_execute)

    tool = _make_task_tool(
        _FakeAgent(),
        {
            "action": "start",
            "tool_name": "code_execution_tool",
            "tool_args": {"runtime": "terminal", "code": "make"},
        },
    )
    response = await tool.execute()

    assert calls == [("code_execution_tool", {"runtime": "terminal", "code": "make", "wait": False})]
    assert json.loads(response.message)["task_id"] == "task-deadbeef"


@pytest.mark.asyncio
async def test_task_tool_start_uses_isolated_worker_for_other_tools(monkeypatch) -> None:
    from tools import task as task_tool

    monkeypatch.setattr(task_tool, "ensure_tool_allowed", lambda agent, name: None)
    agent = _FakeAgent()
    prefixes: list = []

    async def fake_start(agent_arg, calls, *, id_prefix=None):
        prefixes.append(id_prefix)
        return [
            task_runtime.register_task(
                agent_arg.context,
                tool_name=calls[0].tool_name,
                args=calls[0].tool_args,
                task_id=task_runtime.new_task_id(),
            )
        ]

    monkeypatch.setattr(parallel_tools, "start_parallel_jobs", fake_start)

    tool = _make_task_tool(
        agent,
        {"action": "start", "tool_name": "search_engine", "tool_args": {"query": "hi"}},
    )
    payload = json.loads((await tool.execute()).message)

    assert prefixes == ["task"]
    assert payload["status"] == "started"
    assert payload["task_id"].startswith("task-")
    assert payload["tool_name"] == "search_engine"


@pytest.mark.asyncio
async def test_task_tool_rejects_unknown_action_and_self_start(monkeypatch) -> None:
    from tools import task as task_tool

    monkeypatch.setattr(task_tool, "ensure_tool_allowed", lambda agent, name: None)

    bad_action = await _make_task_tool(_FakeAgent(), {"action": "explode"}).execute()
    assert "Unknown `action`" in bad_action.message

    self_start = await _make_task_tool(
        _FakeAgent(), {"action": "start", "tool_name": "task"}
    ).execute()
    assert "cannot start itself" in self_start.message

    missing = await _make_task_tool(_FakeAgent(), {"action": "status"}).execute()
    assert "requires `task_id`" in missing.message


def test_task_tool_is_not_allowed_inside_parallel() -> None:
    assert "task" in parallel_tools.DISALLOWED_PARALLEL_TOOLS
    with pytest.raises(ValueError, match="cannot be used inside `parallel`"):
        parallel_tools.normalize_parallel_tool_calls(
            [{"tool_name": "task", "tool_args": {"action": "list"}}]
        )

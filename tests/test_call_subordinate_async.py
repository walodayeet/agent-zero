from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import parallel_tools, task_runtime
from helpers.errors import RepairableException
from tools import call_subordinate as sub


class _FakeLogItem:
    def __init__(self) -> None:
        self.content = ""
        self.heading = ""

    def update(self, content=None, heading=None, **kwargs):
        if content is not None:
            self.content = content


class _FakeLog:
    def log(self, *args, **kwargs):
        return _FakeLogItem()


class _FakeContext:
    def __init__(self, ctx_id: str) -> None:
        self.id = ctx_id
        self.data = {}
        self.log = _FakeLog()
        self.task = None
        self.name = ctx_id

    def get_data(self, key, recursive: bool = True):
        return self.data.get(key)

    def set_data(self, key, value, recursive: bool = True):
        self.data[key] = value

    def run_task(self, func, *args, **kwargs):
        class _InlineTask:
            async def result(self_inner):
                return await func(*args, **kwargs)

        return _InlineTask()


class _FakeAgent:
    def __init__(self, ctx_id: str = "parent") -> None:
        self.context = _FakeContext(ctx_id)
        self.agent_name = "A0"
        self.number = 0

    def read_prompt(self, *args, **kwargs):
        return ""


def _make_tool(monkeypatch, *, same_context: bool = False):
    parent = _FakeAgent()
    child_context = parent.context if same_context else _FakeContext("child-context")
    subordinate = SimpleNamespace(context=child_context, agent_name="A1")
    monkeypatch.setattr(
        sub, "get_or_create_subordinate", lambda *args, **kwargs: subordinate
    )
    tool = sub.Delegation(
        agent=parent,
        name="call_subordinate",
        method=None,
        args={},
        message="",
        loop_data=None,
    )
    tool.log = _FakeLogItem()
    return tool, parent, subordinate


def _jobs(agent) -> dict:
    return parallel_tools._jobs_for_context(agent.context)


@pytest.mark.asyncio
async def test_subordinate_wait_false_returns_fast_and_collects_once(monkeypatch) -> None:
    tool, parent, subordinate = _make_tool(monkeypatch)

    async def fake_run(parent_agent, child, message, attachments=None):
        await asyncio.sleep(0.4)
        return "CHILD RESULT"

    monkeypatch.setattr(sub, "run_subordinate", fake_run)

    started = time.monotonic()
    response = await tool.execute(message="do the work", wait=False)
    elapsed = time.monotonic() - started

    assert elapsed < 0.2
    payload = json.loads(response.message)
    assert payload["status"] == "started"
    assert payload["task_id"].startswith("task-")
    assert payload["context_id"] == "child-context"
    assert payload["kind"] == "subordinate"

    job = _jobs(parent)[payload["task_id"]]
    assert job.deferred_task is subordinate.context.task
    assert subordinate.context.task is not None

    snapshots = await task_runtime.await_tasks(parent, [payload["task_id"]], timeout=5)
    assert snapshots[0]["state"] == "success"
    assert snapshots[0]["result"] == "CHILD RESULT"
    assert _jobs(parent) == {}
    with pytest.raises(ValueError, match="Unknown task id"):
        await task_runtime.await_tasks(parent, [payload["task_id"]], timeout=1)


@pytest.mark.asyncio
async def test_subordinate_wait_false_cancel_stops_the_child_run(monkeypatch) -> None:
    tool, parent, subordinate = _make_tool(monkeypatch)

    async def fake_run(parent_agent, child, message, attachments=None):
        await asyncio.sleep(30)
        return "never"

    monkeypatch.setattr(sub, "run_subordinate", fake_run)

    response = await tool.execute(message="long job", wait=False)
    task_id = json.loads(response.message)["task_id"]

    snapshots = await task_runtime.cancel_tasks(parent, [task_id])
    assert snapshots[0]["state"] == "cancelled"
    assert _jobs(parent) == {}
    deferred = subordinate.context.task
    assert deferred is None or not deferred.is_alive()


@pytest.mark.asyncio
async def test_subordinate_wait_true_is_still_blocking(monkeypatch) -> None:
    tool, parent, _subordinate = _make_tool(monkeypatch)

    async def fake_run(parent_agent, child, message, attachments=None):
        return "SYNC RESULT"

    monkeypatch.setattr(sub, "run_subordinate", fake_run)

    # Blocking is opt-in now; the default starts the child in the background.
    response = await tool.execute(message="do the work", wait=True)

    assert response.message == "SYNC RESULT"
    assert response.additional == {"context_id": "child-context"}
    assert _jobs(parent) == {}


@pytest.mark.asyncio
async def test_subordinate_wait_false_requires_own_context(monkeypatch) -> None:
    tool, _parent, _subordinate = _make_tool(monkeypatch, same_context=True)

    with pytest.raises(RepairableException, match="own context"):
        await tool.execute(message="do the work", wait=False)

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import parallel_tools, task_runtime
from plugins._code_execution.tools import code_execution_tool as code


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
    def log(self, *args, **kwargs):
        return _FakeLogItem()


class _FakeContext:
    def __init__(self) -> None:
        self.id = "ctx"
        self.data = {}
        self.log = _FakeLog()

    def get_data(self, key, recursive: bool = True):
        return self.data.get(key)

    def set_data(self, key, value, recursive: bool = True):
        self.data[key] = value


class _FakeSession:
    """PTY stand-in: first read is silent, the second reports completion."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.reads = 0
        self.closed = 0
        self.terminated = False

    async def send_command(self, command: str) -> None:
        self.sent.append(command)

    async def read_output(self, timeout: float = 0, reset_full_output: bool = False):
        self.reads += 1
        if self.reads == 1:
            return "", None
        return "done\n$ ", ("done\n$ " if self.reads == 2 else None)

    def is_terminated(self) -> bool:
        return self.terminated

    async def close(self) -> None:
        self.closed += 1
        self.terminated = True


def _cfg() -> dict:
    return {
        "ssh_enabled": False,
        "ssh_addr": "localhost",
        "ssh_port": 55022,
        "ssh_user": "root",
        "ssh_pass": "",
        "code_exec_timeouts": {
            "first_output_timeout": 30,
            "between_output_timeout": 15,
            "max_exec_timeout": 240,
            "dialog_timeout": 5,
        },
        "output_timeouts": {
            "first_output_timeout": 120,
            "between_output_timeout": 60,
            "max_exec_timeout": 600,
            "dialog_timeout": 5,
        },
        "prompt_patterns": [r"[$#]\s*$"],
        "dialog_patterns": [],
    }


def _make_tool(monkeypatch, session: _FakeSession, *, running: bool = False):
    ctx = _FakeContext()
    agent = SimpleNamespace(
        handle_intervention=AsyncMock(),
        context=ctx,
        agent_name="A0",
        number=0,
        config=SimpleNamespace(profile="agent0"),
        read_prompt=lambda *a, **k: "prompt",
    )
    tool = object.__new__(code.CodeExecution)
    tool.agent = agent
    tool.name = "code_execution_tool"
    tool.args = {
        "runtime": "terminal",
        "session": 0,
        "code": "sleep 1",
        "wait": False,
    }
    tool.log = _FakeLogItem()
    tool.message = ""
    tool.method = None
    tool.loop_data = None
    tool.progress = ""
    tool.state = code.State(
        shells={0: code.ShellWrap(id=0, session=session, running=running)},
    )
    tool.prepare_state = AsyncMock(return_value=tool.state)
    tool.format_command_for_output = lambda command: command[:100]
    tool.fix_full_output = lambda output: output
    monkeypatch.setattr(code.plugins, "get_plugin_config", lambda *a, **kw: _cfg())

    from plugins._code_execution.helpers.destinations import ExecutionDestination

    async def _resolve_destination(_agent, requested):
        return ExecutionDestination(
            "local", "local", "Agent Zero system",
            "The operating system running Agent Zero",
        )

    monkeypatch.setattr(code, "resolve_code_execution_destination", _resolve_destination)
    return tool, agent


def _jobs(agent) -> dict:
    return parallel_tools._jobs_for_context(agent.context)


@pytest.mark.asyncio
async def test_terminal_wait_false_returns_immediately_then_yields_output(monkeypatch) -> None:
    session = _FakeSession()
    tool, agent = _make_tool(monkeypatch, session)
    session.read_output = AsyncMock(side_effect=_fake_reads(session))

    started = time.monotonic()
    response = await tool.execute()
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    payload = json.loads(response.message)
    assert payload["status"] == "started"
    assert payload["task_id"].startswith("task-")
    assert payload["state"] == "running"
    assert session.sent == ["sleep 1"]

    job = _jobs(agent)[payload["task_id"]]
    assert job.kind == "terminal"
    assert job.tool_args["session"] == 0

    snapshots = await task_runtime.await_tasks(agent, [payload["task_id"]], timeout=5)
    assert snapshots[0]["state"] == "success"
    assert "done" in snapshots[0]["result"]
    # every poll must allow the PTY reader to drain (timeout=0 returns nothing)
    polled_timeouts = [call.kwargs.get("timeout") for call in session.read_output.await_args_list]
    assert polled_timeouts and all(value and value > 0 for value in polled_timeouts)
    # the shell is idle again and the task was delivered once
    assert tool.state.shells[0].running is False
    assert _jobs(agent) == {}


def _fake_reads(session: _FakeSession):
    counters = {"n": 0}

    async def read_output(timeout: float = 0, reset_full_output: bool = False):
        counters["n"] += 1
        if counters["n"] == 1:
            return "", None
        return "done\n$ ", ("done\n$ " if counters["n"] == 2 else None)

    return read_output


@pytest.mark.asyncio
async def test_terminal_wait_false_cancel_closes_the_session(monkeypatch) -> None:
    session = _FakeSession()
    tool, agent = _make_tool(monkeypatch, session)

    response = await tool.execute()
    task_id = json.loads(response.message)["task_id"]

    snapshots = await task_runtime.cancel_tasks(agent, [task_id])
    assert snapshots[0]["state"] == "cancelled"
    assert session.closed == 1
    assert 0 not in tool.state.shells
    assert _jobs(agent) == {}


@pytest.mark.asyncio
async def test_terminal_wait_true_keeps_blocking_behaviour(monkeypatch) -> None:
    session = _FakeSession()
    tool, _agent = _make_tool(monkeypatch, session)
    tool.args["wait"] = True
    tool.execute_terminal_command = AsyncMock(return_value="SYNC OUTPUT")

    response = await tool.execute()

    assert response.message == "SYNC OUTPUT"
    tool.execute_terminal_command.assert_awaited_once()
    assert session.sent == []


@pytest.mark.asyncio
async def test_terminal_wait_false_rejected_inside_parallel_worker(monkeypatch) -> None:
    session = _FakeSession()
    tool, _agent = _make_tool(monkeypatch, session)
    monkeypatch.setattr(
        parallel_tools, "get_parallel_worker_job", lambda _agent: SimpleNamespace(result=None)
    )

    response = await tool.execute()

    assert "cannot be started inside a `parallel` job" in response.message
    assert session.sent == []


@pytest.mark.asyncio
async def test_terminal_background_alias_starts_a_background_job(monkeypatch) -> None:
    session = _FakeSession()
    tool, agent = _make_tool(monkeypatch, session)
    tool.args.pop("wait", None)
    tool.args["background"] = True
    session.read_output = AsyncMock(side_effect=_fake_reads(session))

    response = await tool.execute()

    payload = json.loads(response.message)
    assert payload["status"] == "started"
    assert payload["task_id"].startswith("task-")
    assert session.sent == ["sleep 1"]
    assert _jobs(agent)[payload["task_id"]].kind == "terminal"


@pytest.mark.asyncio
async def test_terminal_wait_false_reports_running_session(monkeypatch) -> None:
    session = _FakeSession()
    tool, agent = _make_tool(monkeypatch, session, running=True)

    response = await tool.execute()

    assert "still running" in response.message
    assert session.sent == []
    assert _jobs(agent) == {}



@pytest.mark.asyncio
async def test_background_terminal_drains_without_polling_and_bounds_memory(monkeypatch) -> None:
    class _LargeSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self._sent_big = False

        async def read_output(self, timeout: float = 0, reset_full_output: bool = False):
            if not self._sent_big:
                self._sent_big = True
                return "X" * (2 * 1024 * 1024), "tail $ "
            self.terminated = True
            return "", None

    session = _LargeSession()
    tool, agent = _make_tool(monkeypatch, session)
    response = await tool.execute()
    task_id = json.loads(response.message)["task_id"]
    # No task status/await calls: the continuous drain must finish on its own.
    for _ in range(100):
        if _jobs(agent)[task_id].state in parallel_tools.TERMINAL_STATES:
            break
        await __import__("asyncio").sleep(0.01)
    job = _jobs(agent)[task_id]
    assert job.state == "success"
    assert len(job.output) <= 1_048_576
    assert job.preview is not None
    await task_runtime.collect_tasks(agent, [task_id])



@pytest.mark.asyncio
async def test_background_drain_appends_only_stream_deltas(monkeypatch) -> None:
    class _ChunkSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self._n = 0

        async def read_output(self, timeout: float = 0, reset_full_output: bool = False):
            self._n += 1
            if self._n == 1:
                return "one\n", "one\n"
            self.terminated = True
            return "one\ntwo\n$ ", "two\n$ "

    session = _ChunkSession()
    tool, agent = _make_tool(monkeypatch, session)
    response = await tool.execute()
    task_id = json.loads(response.message)["task_id"]
    for _ in range(100):
        if _jobs(agent)[task_id].state in parallel_tools.TERMINAL_STATES:
            break
        await __import__("asyncio").sleep(0.01)
    job = _jobs(agent)[task_id]
    assert job.state == "success"
    assert job.output.count("one") == 1, job.output
    assert job.output.count("two") == 1, job.output
    await task_runtime.collect_tasks(agent, [task_id])


class _ExitingSession(_FakeSession):
    """Terminates with a non-zero exit code after the first output tick."""

    def __init__(self, exit_code: int = 7) -> None:
        super().__init__()
        self.exit_code = exit_code

    async def read_output(self, timeout: float = 0, reset_full_output: bool = False):
        self.reads += 1
        if self.reads == 1:
            return "before\n", "before\n"
        self.terminated = True
        return "before\nexit\n", "exit\n"

    def get_exit_code(self) -> int:
        return self.exit_code


@pytest.mark.asyncio
async def test_background_task_reports_nonzero_exit_instead_of_success(monkeypatch) -> None:
    session = _ExitingSession(exit_code=7)
    tool, agent = _make_tool(monkeypatch, session)

    payload = json.loads((await tool.execute()).message)
    snapshots = await task_runtime.await_tasks(agent, [payload["task_id"]], timeout=5)

    assert snapshots[0]["state"] == "error"
    assert "exit code 7" in json.dumps(snapshots[0])


class _PromptLikeOutputSession(_FakeSession):
    """Prints a prompt-looking line in the middle, then keeps working."""

    async def read_output(self, timeout: float = 0, reset_full_output: bool = False):
        self.reads += 1
        # The prompt-looking line is part of the command's own output and is
        # followed by real output, so it must not be treated as the shell prompt.
        if self.reads == 1:
            return "user@host:~$ \nstarting\n", "user@host:~$ \nstarting\n"
        if self.reads == 2:
            return "user@host:~$ \nstarting\nstill working\n", "still working\n"
        self.terminated = True
        return "user@host:~$ \nstarting\nstill working\ndone\n", "done\n"


@pytest.mark.asyncio
async def test_prompt_like_output_midstream_does_not_end_the_task(monkeypatch) -> None:
    """Only the final line may be treated as a prompt (no early completion)."""
    session = _PromptLikeOutputSession()
    tool, agent = _make_tool(monkeypatch, session)

    payload = json.loads((await tool.execute()).message)
    snapshots = await task_runtime.await_tasks(agent, [payload["task_id"]], timeout=5)

    assert "done" in (snapshots[0].get("result") or ""), snapshots[0]


@pytest.mark.asyncio
async def test_missing_runtime_defaults_to_terminal(monkeypatch) -> None:
    """A call carrying only `code` must run, not bounce with "needs runtime"."""
    session = _FakeSession()
    tool, agent = _make_tool(monkeypatch, session)
    tool.args = {"session": 0, "code": "echo hi"}
    session.read_output = AsyncMock(side_effect=_fake_reads(session))

    calls = []
    async def _fake_terminal(cfg, session, command, reset=False):
        calls.append(command)
        return "ran"

    monkeypatch.setattr(tool, "execute_terminal_command", _fake_terminal)

    response = await tool.execute()

    assert calls == ["echo hi"]
    assert "needs `runtime`" not in str(response.message)


@pytest.mark.asyncio
async def test_parallel_job_completion_does_not_close_the_shared_terminal(monkeypatch) -> None:
    """One `parallel` call must not tear down the PTY its siblings are using.

    Terminal sessions live in agent-level state, so closing them when a single
    parallel job finished killed the shell under the other calls with `running`
    still true — their wait loop then spun until the whole turn looked stuck.
    """
    session = _FakeSession()
    tool, _agent = _make_tool(monkeypatch, session)
    tool.args["wait"] = True
    session.read_output = AsyncMock(side_effect=_fake_reads(session))
    monkeypatch.setattr(
        parallel_tools, "get_parallel_worker_job", lambda _agent: SimpleNamespace(result=None)
    )

    response = await tool.execute()

    assert response.message
    assert session.closed == 0, "a finished parallel job closed the shared PTY"


@pytest.mark.asyncio
async def test_concurrent_calls_on_one_session_serialize(monkeypatch) -> None:
    """Two calls targeting one PTY queue up instead of interleaving input."""
    import asyncio

    gate = asyncio.Event()

    class _BlockingSession(_FakeSession):
        async def send_command(self, command: str) -> None:
            self.sent.append(command)
            if len(self.sent) == 1:
                await gate.wait()

    session = _BlockingSession()
    tool, agent = _make_tool(monkeypatch, session)
    tool.args["wait"] = True
    monkeypatch.setattr(
        parallel_tools, "get_parallel_worker_job", lambda _agent: SimpleNamespace(result=None)
    )

    def _clone():
        clone = object.__new__(code.CodeExecution)
        clone.__dict__.update(tool.__dict__)
        clone.state = tool.state
        clone.agent = agent
        return clone

    async def _prompt_now(self, timeout=0, reset_full_output=False):
        return "done\n$ ", "done\n$ "

    session.read_output = _prompt_now.__get__(session, type(session))
    first = asyncio.create_task(tool.execute())
    await asyncio.sleep(0.05)
    second = asyncio.create_task(_clone().execute())
    await asyncio.sleep(0.1)

    assert len(session.sent) == 1, "second call wrote into a busy PTY"

    gate.set()
    await asyncio.gather(first, second)
    assert len(session.sent) == 2


@pytest.mark.asyncio
async def test_subagent_context_still_tears_down_its_own_shells(monkeypatch) -> None:
    """A subagent/task context owns its state; nothing else closes `_cet_state`.

    Removing the teardown entirely (to stop sibling PTYs dying) would leak one
    shell per parallel job for the process lifetime, so it is scoped: user
    contexts keep their shared shells, subagent contexts still close.
    """
    session = _FakeSession()
    tool, agent = _make_tool(monkeypatch, session)
    tool.args["wait"] = True
    agent.context.type = SimpleNamespace(value="task")
    session.read_output = AsyncMock(side_effect=_fake_reads(session))
    monkeypatch.setattr(
        parallel_tools, "get_parallel_worker_job", lambda _agent: SimpleNamespace(result=None)
    )

    await tool.execute()

    assert session.closed == 1, "a subagent job leaked its PTY"


@pytest.mark.asyncio
async def test_user_context_keeps_shared_shells_alive(monkeypatch) -> None:
    session = _FakeSession()
    tool, agent = _make_tool(monkeypatch, session)
    tool.args["wait"] = True
    agent.context.type = SimpleNamespace(value="user")
    session.read_output = AsyncMock(side_effect=_fake_reads(session))
    monkeypatch.setattr(
        parallel_tools, "get_parallel_worker_job", lambda _agent: SimpleNamespace(result=None)
    )

    await tool.execute()

    assert session.closed == 0, "the user agent's shared PTY was closed under a sibling"

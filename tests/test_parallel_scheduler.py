"""Portable parallel scheduler: dependency DAG, safety metadata, result ordering."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from helpers import parallel_tools


PROJECT_ROOT = Path(__file__).resolve().parents[1]


# --- harness ---------------------------------------------------------------


class _FakeLogItem:
    def __init__(self, type_, heading="", content="", kvps=None, id_=None, **kwargs) -> None:
        self.type = type_
        self.heading = heading
        self.content = content
        self.kvps = dict(kvps or {})
        self.id = id_

    def update(self, content=None, kvps=None, **kwargs):
        if content is not None:
            self.content = content


class _FakeLog:
    def __init__(self) -> None:
        self.items = []

    def log(self, type, heading="", content="", kvps=None, id=None, **kwargs):
        item = _FakeLogItem(type, heading, content, kvps, id, **kwargs)
        self.items.append(item)
        return item


class _FakeContext:
    def __init__(self) -> None:
        self.id = "ctx"
        self.data: dict[str, object] = {}
        self.log = _FakeLog()
        self.task = None

    def get_data(self, key: str, recursive: bool = True):
        return self.data.get(key)

    def set_data(self, key: str, value, recursive: bool = True):
        self.data[key] = value


class _FakeAgent:
    def __init__(self) -> None:
        self.context = _FakeContext()
        self.agent_name = "A0"
        self.number = 0
        self.tool_results = []

    def hist_add_tool_result(self, tool_name, tool_result, **kwargs):
        self.tool_results.append((tool_name, tool_result, kwargs))

    def hist_add_message(self, ai, content, tokens=0, **kwargs):
        pass


class _LoopDeferredTask:
    """DeferredTask replacement that schedules on the running pytest event loop."""

    def __init__(self, thread_name=None) -> None:
        self.thread_name = thread_name
        self._task: asyncio.Task | None = None
        self.killed = 0

    def start_task(self, func, *args):
        self._task = asyncio.ensure_future(func(*args))
        return self

    def is_ready(self):
        return bool(self._task and self._task.done())

    def is_alive(self):
        return bool(self._task and not self._task.done())

    async def result(self):
        assert self._task is not None
        return await self._task

    def kill(self):
        self.killed += 1
        if self._task and not self._task.done():
            self._task.cancel()

    def add_child_task(self, task, terminate_thread=False):
        pass


def _patch_scheduler(monkeypatch, agent: _FakeAgent) -> None:
    monkeypatch.setattr(parallel_tools, "DeferredTask", _LoopDeferredTask)
    monkeypatch.setattr(
        parallel_tools,
        "_get_job",
        lambda _context_id, job_id: agent.context.data.get(
            parallel_tools.PARALLEL_JOBS_KEY, {}
        ).get(job_id),
    )
    monkeypatch.setattr(
        parallel_tools, "_resolve_parallel_tool", lambda *_a, **_k: None
    )


def _record_runner(monkeypatch, *, durations: dict[int, float] | None = None, fail: set[int] | None = None):
    durations = durations or {}
    fail = fail or set()
    events: list[tuple[str, int, float]] = []

    async def fake_run_direct(_parent_context_id, job):
        start = time.perf_counter()
        events.append(("start", job.index, start))
        await asyncio.sleep(durations.get(job.index, 0.0))
        events.append(("end", job.index, time.perf_counter()))
        if job.index in fail:
            raise RuntimeError(f"boom-{job.index}")
        return f"result-{job.index}"

    monkeypatch.setattr(parallel_tools, "_run_direct_tool_job", fake_run_direct)
    return events


def _span(events, index):
    start = next(t for kind, i, t in events if kind == "start" and i == index)
    end = next(t for kind, i, t in events if kind == "end" and i == index)
    return start, end


# --- dependency parsing / DAG validation -----------------------------------


def test_depends_on_accepts_indices_ids_and_single_values() -> None:
    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"id": "docs", "tool_name": "search_engine", "tool_args": {"query": "a"}},
            {"tool_name": "search_engine", "tool_args": {"query": "b"}, "depends_on": "docs"},
            {"tool_name": "search_engine", "tool_args": {"query": "c"}, "depends_on": [0, 1]},
            {"tool_name": "search_engine", "tool_args": {"query": "d", "depends_on": [2]}},
        ]
    )

    assert [call.depends_on for call in calls] == [(), (0,), (0, 1), (2,)]
    assert [call.safety for call in calls] == ["read"] * 4
    assert calls[0].call_id == "docs"
    # `depends_on` never leaks into the tool arguments.
    assert calls[3].tool_args == {"query": "d"}


def test_depends_on_rejects_cycles_and_self_dependencies() -> None:
    with pytest.raises(ValueError, match="depends_on cycle"):
        parallel_tools.normalize_parallel_tool_calls(
            [
                {"tool_name": "search_engine", "tool_args": {"query": "a"}, "depends_on": [1]},
                {"tool_name": "search_engine", "tool_args": {"query": "b"}, "depends_on": [0]},
            ]
        )

    with pytest.raises(ValueError, match="depends_on cycle"):
        parallel_tools.normalize_parallel_tool_calls(
            [
                {"id": "a", "tool_name": "search_engine", "tool_args": {}, "depends_on": ["b"]},
                {"id": "b", "tool_name": "search_engine", "tool_args": {}, "depends_on": ["c"]},
                {"id": "c", "tool_name": "search_engine", "tool_args": {}, "depends_on": ["a"]},
            ]
        )

    with pytest.raises(ValueError, match="cannot depend on itself"):
        parallel_tools.normalize_parallel_tool_calls(
            [{"tool_name": "search_engine", "tool_args": {}, "depends_on": [0]}]
        )


@pytest.mark.parametrize(
    "depends_on,message",
    [
        ([5], "references index 5"),
        ([-1], "references index -1"),
        (["missing"], "unknown call id 'missing'"),
        ([True], "must be indices or call ids"),
        ({"a": 1}, "must be an index, a call id, or an array"),
    ],
)
def test_depends_on_rejects_invalid_references(depends_on, message) -> None:
    with pytest.raises(ValueError, match=message):
        parallel_tools.normalize_parallel_tool_calls(
            [
                {
                    "tool_name": "search_engine",
                    "tool_args": {"query": "a"},
                    "depends_on": depends_on,
                }
            ]
        )


def test_depends_on_rejects_duplicate_call_ids() -> None:
    with pytest.raises(ValueError, match="Duplicate tool_calls id"):
        parallel_tools.normalize_parallel_tool_calls(
            [
                {"id": "same", "tool_name": "search_engine", "tool_args": {}},
                {"id": "same", "tool_name": "search_engine", "tool_args": {}},
            ]
        )


def test_numeric_call_id_is_rejected_to_avoid_index_confusion() -> None:
    with pytest.raises(ValueError, match="non-numeric id"):
        parallel_tools.normalize_parallel_tool_calls(
            [{"id": "7", "tool_name": "search_engine", "tool_args": {}}]
        )


# --- safety metadata -------------------------------------------------------


@pytest.mark.parametrize(
    "tool_name,args,expected",
    [
        ("search_engine", {"query": "x"}, "read"),
        ("vision_load", {"paths": ["a.png"]}, "read"),
        ("wait", {"seconds": 1}, "idempotent"),
        ("text_editor", {"action": "read", "path": "a.md"}, "read"),
        ("text_editor", {"action": "write", "path": "a.md"}, "write"),
        ("text_editor", {"path": "a.md"}, "write"),
        ("code_execution_tool", {"runtime": "terminal", "code": "ls"}, "write"),
        ("notify_user", {"message": "hi"}, "write"),
        ("scheduler", {"method": "list_tasks"}, "write"),
        ("call_subordinate", {"message": "go", "reset": True}, "idempotent"),
        ("call_subordinate", {"message": "go", "context_id": "abc"}, "write"),
        ("some_plugin_tool", {"anything": 1}, "unknown"),
    ],
)
def test_tool_safety_classification(tool_name, args, expected) -> None:
    assert parallel_tools.tool_safety(tool_name, args) == expected


def test_explicit_parallel_batch_trusts_independence_for_side_effectful_calls() -> None:
    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"tool_name": "search_engine", "tool_args": {"query": "a"}},
            {"tool_name": "code_execution_tool", "tool_args": {"code": "ls"}},
            {"tool_name": "text_editor", "tool_args": {"action": "write", "path": "a"}},
            {"tool_name": "search_engine", "tool_args": {"query": "b"}},
            {"tool_name": "code_execution_tool", "tool_args": {"code": "pwd"}},
        ]
    )

    # Explicit `parallel` is the model's independence declaration; only
    # depends_on may add ordering. Automatic/native batches use implicit edges.
    assert [call.depends_on for call in calls] == [(), (), (), (), ()]
    assert [call.safety for call in calls] == [
        "read",
        "write",
        "write",
        "read",
        "write",
    ]

    serialized = parallel_tools.resolve_parallel_schedule(
        calls, implicit_serialize=True
    )
    assert [call.depends_on for call in serialized] == [(), (), (1,), (), (2,)]


def test_read_only_calls_never_gain_implicit_dependencies() -> None:
    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"tool_name": "search_engine", "tool_args": {"query": "a"}},
            {"tool_name": "vision_load", "tool_args": {"paths": ["a.png"]}},
            {"tool_name": "wait", "tool_args": {"seconds": 1}},
            {"tool_name": "call_subordinate", "tool_args": {"message": "m", "reset": True}},
        ]
    )

    assert [call.depends_on for call in calls] == [(), (), (), ()]


def test_implicit_serialization_does_not_create_a_cycle() -> None:
    # Explicit edge 1 -> 0 (call 1 needs call 0's result) plus implicit chaining
    # of two writes must not close a loop.
    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {
                "tool_name": "text_editor",
                "tool_args": {"action": "write", "path": "a"},
                "depends_on": [1],
            },
            {"tool_name": "text_editor", "tool_args": {"action": "write", "path": "b"}},
        ]
    )

    assert calls[0].depends_on == (1,)
    assert calls[1].depends_on == ()


# --- behavioural scheduling ------------------------------------------------


@pytest.mark.asyncio
async def test_independent_calls_run_concurrently_and_dependent_waits(monkeypatch) -> None:
    agent = _FakeAgent()
    _patch_scheduler(monkeypatch, agent)
    events = _record_runner(
        monkeypatch,
        durations={0: 0.2, 1: 0.2, 2: 0.05},
    )

    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"id": "left", "tool_name": "search_engine", "tool_args": {"query": "a"}},
            {"id": "right", "tool_name": "search_engine", "tool_args": {"query": "b"}},
            {
                "tool_name": "search_engine",
                "tool_args": {"query": "c"},
                "depends_on": ["left", "right"],
            },
        ]
    )

    wall = time.perf_counter()
    jobs = await parallel_tools.start_parallel_jobs(agent, calls)  # type: ignore[arg-type]
    results = await parallel_tools.await_parallel_jobs(
        agent, [job.id for job in jobs], timeout=10  # type: ignore[arg-type]
    )
    wall = time.perf_counter() - wall

    assert [result["state"] for result in results] == ["success", "success", "success"]
    assert [result["result"] for result in results] == [
        "result-0",
        "result-1",
        "result-2",
    ]

    left_start, left_end = _span(events, 0)
    right_start, right_end = _span(events, 1)
    dependent_start, _ = _span(events, 2)
    # 0 and 1 overlap, 2 starts after both are done.
    assert left_start < right_end and right_start < left_end
    assert dependent_start >= max(left_end, right_end)
    # Dependency-bound walltime, not the sum of all three.
    assert wall < 0.55


@pytest.mark.asyncio
async def test_fan_out_walltime_is_concurrent_not_serial(monkeypatch) -> None:
    agent = _FakeAgent()
    _patch_scheduler(monkeypatch, agent)
    _record_runner(monkeypatch, durations={index: 0.2 for index in range(6)})

    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"tool_name": "search_engine", "tool_args": {"query": f"q{index}"}}
            for index in range(6)
        ]
    )

    wall = time.perf_counter()
    jobs = await parallel_tools.start_parallel_jobs(agent, calls)  # type: ignore[arg-type]
    results = await parallel_tools.await_parallel_jobs(
        agent, [job.id for job in jobs], timeout=10  # type: ignore[arg-type]
    )
    wall = time.perf_counter() - wall

    assert all(result["state"] == "success" for result in results)
    # 6 x 0.2s serial would be >= 1.2s.
    assert wall < 0.6, f"fan-out took {wall:.3f}s; expected concurrent scheduling"


@pytest.mark.asyncio
async def test_explicit_parallel_terminal_jobs_run_concurrently(monkeypatch) -> None:
    agent = _FakeAgent()
    _patch_scheduler(monkeypatch, agent)
    events = _record_runner(monkeypatch, durations={index: 0.1 for index in range(3)})

    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"tool_name": "code_execution_tool", "tool_args": {"code": "one"}},
            {"tool_name": "code_execution_tool", "tool_args": {"code": "two"}},
            {"tool_name": "code_execution_tool", "tool_args": {"code": "three"}},
        ]
    )
    jobs = await parallel_tools.start_parallel_jobs(agent, calls)  # type: ignore[arg-type]
    await parallel_tools.await_parallel_jobs(
        agent, [job.id for job in jobs], timeout=10  # type: ignore[arg-type]
    )

    starts = [_span(events, i)[0] for i in range(3)]
    ends = [_span(events, i)[1] for i in range(3)]
    assert max(starts) < min(ends), "explicit parallel terminal jobs must overlap"


@pytest.mark.asyncio
async def test_failed_dependency_is_isolated_from_independent_siblings(monkeypatch) -> None:
    agent = _FakeAgent()
    _patch_scheduler(monkeypatch, agent)
    events = _record_runner(monkeypatch, fail={0})

    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"tool_name": "code_execution_tool", "tool_args": {"code": "boom"}},
            {"tool_name": "search_engine", "tool_args": {"query": "independent"}},
            {
                "tool_name": "text_editor",
                "tool_args": {"action": "write", "path": "a.md"},
                "depends_on": [0],
            },
        ]
    )
    jobs = await parallel_tools.start_parallel_jobs(agent, calls)  # type: ignore[arg-type]
    results = await parallel_tools.await_parallel_jobs(
        agent, [job.id for job in jobs], timeout=10  # type: ignore[arg-type]
    )

    assert [result["state"] for result in results] == ["error", "success", "error"]
    assert results[1]["result"] == "result-1"
    assert "Dependency job" in results[2]["error"]
    assert "not started" in results[2]["error"]
    # The blocked dependent never executed.
    started = [index for kind, index, _ts in events if kind == "start"]
    assert started == [0, 1]


@pytest.mark.asyncio
async def test_cancelled_dependency_cancels_dependent(monkeypatch) -> None:
    agent = _FakeAgent()
    _patch_scheduler(monkeypatch, agent)
    _record_runner(monkeypatch, durations={0: 0.05})

    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"id": "first", "tool_name": "code_execution_tool", "tool_args": {"code": "a"}},
            {
                "tool_name": "text_editor",
                "tool_args": {"action": "write", "path": "b.md"},
                "depends_on": ["first"],
            },
        ]
    )
    jobs = await parallel_tools.start_parallel_jobs(agent, calls)  # type: ignore[arg-type]
    first, dependent = jobs

    await parallel_tools.cancel_parallel_jobs(agent, [first.id])  # type: ignore[arg-type]
    results = await parallel_tools.await_parallel_jobs(
        agent, [dependent.id], timeout=10  # type: ignore[arg-type]
    )

    assert results[0]["state"] in {"cancelled", "error"}
    assert results[0]["state"] != "success"


@pytest.mark.asyncio
async def test_cancel_while_waiting_on_dependency_leaves_dependency_running(monkeypatch) -> None:
    agent = _FakeAgent()
    _patch_scheduler(monkeypatch, agent)
    events = _record_runner(monkeypatch, durations={0: 0.4})

    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"id": "slow", "tool_name": "code_execution_tool", "tool_args": {"code": "sleep"}},
            {
                "tool_name": "text_editor",
                "tool_args": {"action": "write", "path": "c.md"},
                "depends_on": ["slow"],
            },
        ]
    )
    jobs = await parallel_tools.start_parallel_jobs(agent, calls)  # type: ignore[arg-type]
    slow, waiting = jobs
    assert waiting.state == "pending"

    snapshots = await parallel_tools.cancel_parallel_jobs(agent, [waiting.id])  # type: ignore[arg-type]

    assert snapshots[0]["state"] == "cancelled"
    assert waiting.deferred_task is not None and waiting.deferred_task.killed >= 1
    assert waiting.id not in agent.context.data[parallel_tools.PARALLEL_JOBS_KEY]

    results = await parallel_tools.await_parallel_jobs(agent, [slow.id], timeout=10)  # type: ignore[arg-type]
    assert results[0]["state"] == "success"
    assert [index for kind, index, _ts in events if kind == "start"] == [0]


@pytest.mark.asyncio
async def test_dependents_start_pending_and_expose_metadata(monkeypatch) -> None:
    agent = _FakeAgent()
    _patch_scheduler(monkeypatch, agent)
    _record_runner(monkeypatch, durations={0: 0.2})

    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"id": "docs", "tool_name": "search_engine", "tool_args": {"query": "a"}},
            {
                "tool_name": "text_editor",
                "tool_args": {"action": "write", "path": "a.md"},
                "depends_on": ["docs"],
            },
        ]
    )
    jobs = await parallel_tools.start_parallel_jobs(agent, calls)  # type: ignore[arg-type]
    first, dependent = jobs

    assert first.state == "running"
    assert first.started_at is not None
    assert dependent.state == "pending"
    assert dependent.started_at is None
    assert dependent.depends_on == (first.id,)
    assert dependent.safety == "write"

    payload = json.loads(parallel_tools.format_started_jobs([first, dependent]))
    assert payload["jobs"][0]["call_id"] == "docs"
    assert payload["jobs"][1]["state"] == "pending"
    assert payload["jobs"][1]["depends_on"] == [first.id]
    assert payload["jobs"][1]["safety"] == "write"

    await parallel_tools.refresh_parallel_jobs(agent)  # type: ignore[arg-type]
    assert dependent.state == "pending"

    extras = await parallel_tools.build_parallel_jobs_extras(agent)  # type: ignore[arg-type]
    assert f"waiting on {first.id}" in extras

    await parallel_tools.await_parallel_jobs(
        agent, [first.id, dependent.id], timeout=10  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_results_follow_model_order_when_jobs_finish_out_of_order(monkeypatch) -> None:
    agent = _FakeAgent()
    _patch_scheduler(monkeypatch, agent)
    # Later calls finish first.
    _record_runner(monkeypatch, durations={0: 0.25, 1: 0.1, 2: 0.0})

    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"tool_name": "search_engine", "tool_args": {"query": "slow"}},
            {"tool_name": "search_engine", "tool_args": {"query": "medium"}},
            {"tool_name": "wait", "tool_args": {"seconds": 1}},
        ]
    )
    jobs = await parallel_tools.start_parallel_jobs(agent, calls)  # type: ignore[arg-type]
    results = await parallel_tools.await_parallel_jobs(
        agent, [job.id for job in jobs], timeout=10  # type: ignore[arg-type]
    )

    assert [result["job_id"] for result in results] == [job.id for job in jobs]
    assert [result["result"] for result in results] == [
        "result-0",
        "result-1",
        "result-2",
    ]


@pytest.mark.asyncio
async def test_parallel_tool_end_to_end_keeps_job_apis(monkeypatch) -> None:
    from tools.parallel import ParallelTool

    agent = _FakeAgent()
    _patch_scheduler(monkeypatch, agent)
    _record_runner(monkeypatch, durations={0: 0.05})

    tool = ParallelTool(
        agent,  # type: ignore[arg-type]
        "parallel",
        None,
        {
            "tool_calls": [
                {"id": "first", "tool_name": "search_engine", "tool_args": {"query": "a"}},
                {
                    "tool_name": "search_engine",
                    "tool_args": {"query": "b"},
                    "depends_on": "first",
                },
            ],
            "wait": False,
        },
        "",
        None,
    )

    started = json.loads((await tool.execute(**tool.args)).message)
    assert started["status"] == "started"
    assert [job["state"] for job in started["jobs"]] == ["running", "pending"]
    assert started["jobs"][1]["depends_on"] == [started["jobs"][0]["job_id"]]

    job_ids = [job["job_id"] for job in started["jobs"]]
    collect_tool = ParallelTool(
        agent,  # type: ignore[arg-type]
        "parallel",
        None,
        {"action": "await", "job_ids": job_ids, "timeout": 10},
        "",
        None,
    )
    awaited = json.loads((await collect_tool.execute(**collect_tool.args)).message)
    assert awaited["status"] == "success"
    assert [job["result"] for job in awaited["jobs"]] == ["result-0", "result-1"]

    job_id_map = agent.context.data[parallel_tools.PARALLEL_JOBS_KEY]
    assert set(job_id_map) == set(job_ids)

    await collect_tool.after_execution(
        SimpleNamespace(message="ok", additional=None)
    )
    assert set(agent.context.data[parallel_tools.PARALLEL_JOBS_KEY]) == set()


def test_parallel_prompt_documents_depends_on() -> None:
    prompt = (PROJECT_ROOT / "prompts/agent.system.tool.parallel.md").read_text(
        encoding="utf-8"
    )

    assert "depends_on" in prompt
    assert "Independent calls still run concurrently" in prompt
    assert "Cycles and unknown references are rejected" in prompt


@pytest.mark.asyncio
async def test_dependency_gate_works_across_real_background_event_loop(monkeypatch) -> None:
    """Real DeferredTask workers: independent jobs overlap, dependent starts after."""
    agent = _FakeAgent()
    monkeypatch.setattr(
        parallel_tools,
        "_get_job",
        lambda _context_id, job_id: agent.context.data.get(
            parallel_tools.PARALLEL_JOBS_KEY, {}
        ).get(job_id),
    )
    monkeypatch.setattr(
        parallel_tools, "_resolve_parallel_tool", lambda *_a, **_k: None
    )
    events: list[tuple[str, int, float]] = []
    lock = __import__("threading").Lock()

    async def fake_run_direct(_parent_context_id, job):
        with lock:
            events.append(("start", job.index, time.perf_counter()))
        await asyncio.sleep(0.2 if job.index < 2 else 0.01)
        with lock:
            events.append(("end", job.index, time.perf_counter()))
        return f"result-{job.index}"

    monkeypatch.setattr(parallel_tools, "_run_direct_tool_job", fake_run_direct)

    calls = parallel_tools.normalize_parallel_tool_calls(
        [
            {"tool_name": "search_engine", "tool_args": {"query": "a"}},
            {"tool_name": "search_engine", "tool_args": {"query": "b"}},
            {
                "tool_name": "text_editor",
                "tool_args": {"action": "write", "path": "x.md"},
                "depends_on": [0, 1],
            },
        ]
    )

    wall = time.perf_counter()
    jobs = await parallel_tools.start_parallel_jobs(agent, calls)  # type: ignore[arg-type]
    results = await parallel_tools.await_parallel_jobs(
        agent, [job.id for job in jobs], timeout=15  # type: ignore[arg-type]
    )
    wall = time.perf_counter() - wall

    assert [result["state"] for result in results] == ["success"] * 3
    assert [result["result"] for result in results] == [
        "result-0",
        "result-1",
        "result-2",
    ]
    dependent_start = next(t for kind, idx, t in events if kind == "start" and idx == 2)
    independent_ends = [t for kind, idx, t in events if kind == "end" and idx in (0, 1)]
    assert len(independent_ends) == 2
    assert dependent_start >= max(independent_ends)
    assert wall < 1.2


@pytest.mark.asyncio
async def test_parallel_tool_rejects_dependency_cycle_before_starting_jobs(monkeypatch) -> None:
    from tools.parallel import ParallelTool

    agent = _FakeAgent()
    _patch_scheduler(monkeypatch, agent)

    tool = ParallelTool(
        agent,  # type: ignore[arg-type]
        "parallel",
        None,
        {
            "tool_calls": [
                {"tool_name": "search_engine", "tool_args": {}, "depends_on": [1]},
                {"tool_name": "search_engine", "tool_args": {}, "depends_on": [0]},
            ]
        },
        "",
        None,
    )

    response = await tool.execute(**tool.args)

    assert response.message.startswith("Error:")
    assert "depends_on cycle" in response.message
    assert not agent.context.data.get(parallel_tools.PARALLEL_JOBS_KEY)

"""Subprocess plugin runtime: worker protocol, timeouts, crash recovery, gate."""

import json
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import files
from helpers import plugin_capabilities as caps
from helpers import plugin_subprocess as subproc

HOOK_SOURCE = '''
import json
import os
import time


class Probe:
    def execute(self, **kwargs):
        crash = kwargs.get("crash")
        marker = kwargs.get("crash_marker")
        if crash and marker:
            if not os.path.exists(marker):
                with open(marker, "w", encoding="utf-8") as handle:
                    handle.write("crashed")
                raise SystemExit(3)
        sleep = kwargs.get("sleep")
        if sleep:
            time.sleep(float(sleep))
        out = kwargs.get("out")
        if out:
            row = {"ok": True, "pid": os.getpid(), "value": kwargs.get("value")}
            with open(out, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(row) + "\\n")
        return {"ok": True, "value": kwargs.get("value"), "callable": len, "echo": kwargs.get("echo")}
'''

ASYNC_HOOK_SOURCE = '''
class AsyncProbe:
    async def execute(self, **kwargs):
        return {"ok": True, "value": kwargs.get("value")}
'''


@pytest.fixture()
def plugin(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    monkeypatch.setenv("A0_PLUGIN_GATE", "shadow")
    caps._MANIFEST_CACHE.clear()
    caps._SEEN.clear()
    directory = tmp_path / "usr" / "plugins" / "subp"
    hook = directory / "extensions" / "python" / "monologue_end" / "_10_probe.py"
    hook.parent.mkdir(parents=True)
    (directory / "plugin.yaml").write_text(
        "name: subp\nruntime: subprocess\ncapabilities:\n  - subprocess\n",
        encoding="utf-8",
    )
    hook.write_text(HOOK_SOURCE, encoding="utf-8")
    async_hook = directory / "extensions" / "python" / "monologue_start" / "_10_async.py"
    async_hook.parent.mkdir(parents=True)
    async_hook.write_text(ASYNC_HOOK_SOURCE, encoding="utf-8")
    yield directory
    subproc.stop_all()
    caps._MANIFEST_CACHE.clear()
    caps._SEEN.clear()


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_is_subprocess_plugin_reads_manifest(plugin, tmp_path):
    assert subproc.is_subprocess_plugin(plugin)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "plugin.yaml").write_text("name: legacy\n", encoding="utf-8")
    assert not subproc.is_subprocess_plugin(legacy)
    assert not subproc.is_subprocess_plugin(tmp_path / "absent")


def test_worker_runs_hook_twice_in_same_child(plugin, tmp_path):
    out = tmp_path / "calls.jsonl"
    worker = subproc.PluginWorker("subp", str(plugin), timeout=10)

    first = worker.call("monologue_end", {"out": str(out), "value": 1})
    pid = worker.pid
    assert pid is not None
    assert first == [
        {"ok": True, "value": 1, "callable": "<unserializable>", "echo": None}
    ]

    second = worker.call("monologue_end", {"out": str(out), "value": 2})
    assert second[0]["ok"] is True and second[0]["value"] == 2
    assert worker.pid == pid

    rows = _rows(out)
    assert [row["value"] for row in rows] == [1, 2]
    assert {row["pid"] for row in rows} == {pid}
    worker.stop()
    assert worker.pid is None


def test_worker_timeout_kills_child(plugin):
    worker = subproc.PluginWorker("subp", str(plugin), timeout=10)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        worker.call("monologue_end", {"sleep": 5}, timeout=0.5)
    assert time.monotonic() - started < 4
    assert worker.pid is None


def test_worker_recovers_after_crash(plugin, tmp_path):
    marker = tmp_path / "crash.marker"
    out = tmp_path / "after.jsonl"
    worker = subproc.PluginWorker("subp", str(plugin), timeout=10)
    worker.start()
    original_pid = worker.pid
    assert original_pid is not None

    crashed = worker.call(
        "monologue_end", {"crash": True, "crash_marker": str(marker)}
    )
    assert crashed and crashed[0]["ok"] is False
    assert crashed[0]["error"]
    assert marker.exists()
    assert worker.pid is not None and worker.pid != original_pid

    recovered = worker.call("monologue_end", {"out": str(out), "value": 7})
    assert recovered == [
        {"ok": True, "value": 7, "callable": "<unserializable>", "echo": None}
    ]
    assert [row["pid"] for row in _rows(out)] == [worker.pid]
    worker.stop()


def test_worker_awaits_coroutine_hook(plugin):
    worker = subproc.PluginWorker("subp", str(plugin), timeout=10)
    results = worker.call("monologue_start", {"value": "async"})
    assert results == [{"ok": True, "value": "async"}]
    worker.stop()


def test_unserializable_kwargs_become_marker(plugin):
    worker = subproc.PluginWorker("subp", str(plugin), timeout=10)
    results = worker.call("monologue_end", {"echo": object()})
    assert results[0]["echo"] == "<unserializable>"
    worker.stop()


def test_module_call_dispatches_through_registry(plugin, tmp_path):
    out = tmp_path / "registry.jsonl"
    result = subproc.call("subp", "monologue_end", {"out": str(out), "value": 5})
    assert result[0]["ok"] is True and result[0]["value"] == 5
    worker = subproc.get_worker("subp")
    assert worker.pid == _rows(out)[0]["pid"]
    assert subproc.get_worker("subp") is worker
    subproc.stop_all()
    assert worker.pid is None
    assert subproc.call("unknown_plugin", "monologue_end") == [
        {"ok": False, "error": "plugin 'unknown_plugin' not found"}
    ]


def test_capability_check_denies_under_enforce_until_granted(plugin, tmp_path, monkeypatch):
    out = tmp_path / "gated.jsonl"
    monkeypatch.setenv("A0_PLUGIN_GATE", "enforce")
    caps._MANIFEST_CACHE.clear()

    assert subproc.capability_check("subp", "subprocess") is False
    denied = subproc.call("subp", "monologue_end", {"out": str(out), "value": 1})
    assert denied == [
        {"ok": False, "error": "plugin 'subp' lacks capability 'subprocess'"}
    ]
    assert not out.exists()

    caps.grant("subp", "subprocess")
    assert subproc.capability_check("subp", "subprocess") is True
    allowed = subproc.call("subp", "monologue_end", {"out": str(out), "value": 1})
    assert allowed[0]["ok"] is True
    assert [row["value"] for row in _rows(out)] == [1]

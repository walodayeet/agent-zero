"""Plugin dev reload: watcher, manual reload, state trail and API surface."""
import asyncio
import json
import sys
import threading
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import files, plugin_dev
from helpers import plugins as plugins_helper


@pytest.fixture()
def dev_env(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    monkeypatch.delenv("A0_PLUGIN_DEV", raising=False)
    monkeypatch.delenv("A0_PLUGIN_DEV_INTERVAL", raising=False)
    monkeypatch.setattr(plugin_dev, "_snapshot", {})
    monkeypatch.setattr(plugin_dev, "_initialized", False)
    monkeypatch.setattr(plugin_dev, "_last_reload", None)

    plugin_dir = tmp_path / "usr" / "plugins" / "demo_plugin"
    (plugin_dir / "tools").mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text("name: demo_plugin\n", encoding="utf-8")
    (plugin_dir / "tools" / "echo.py").write_text("# v1\n", encoding="utf-8")
    return tmp_path


def _noop_reload(monkeypatch):
    calls = {"refresh": [], "clear": []}
    monkeypatch.setattr(
        plugins_helper,
        "refresh_plugin_modules",
        lambda names=None: calls["refresh"].append(names),
    )
    monkeypatch.setattr(
        plugins_helper,
        "clear_plugin_cache",
        lambda names=None: calls["clear"].append(names),
    )
    return calls


def _state_lines(base: Path) -> list[dict]:
    path = base / "usr" / "state" / "plugin_dev_reloads.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_disabled_by_default(dev_env):
    status = plugin_dev.status()
    assert status["enabled"] is False
    assert status["interval_s"] == 2.0
    assert status["last_reload"] is None
    assert plugin_dev._thread is None
    assert plugin_dev.start_watcher() is False
    assert plugin_dev._thread is None


def test_interval_env_override(dev_env, monkeypatch):
    monkeypatch.setenv("A0_PLUGIN_DEV_INTERVAL", "0.25")
    assert plugin_dev.status()["interval_s"] == 0.25
    monkeypatch.setenv("A0_PLUGIN_DEV_INTERVAL", "not-a-number")
    assert plugin_dev.status()["interval_s"] == 2.0
    monkeypatch.setenv("A0_PLUGIN_DEV_INTERVAL", "0")
    assert plugin_dev.status()["interval_s"] == 2.0


def test_reload_plugin_refreshes_modules_and_cache(dev_env, monkeypatch):
    calls = _noop_reload(monkeypatch)

    result = plugin_dev.reload_plugin("demo_plugin")

    assert result["ok"] is True
    assert result["plugin"] == "demo_plugin"
    assert result["reloaded_at"]
    assert calls["refresh"] == [["demo_plugin"]]
    assert calls["clear"] == [["demo_plugin"]]
    # reload is appended to the dev state trail
    records = _state_lines(dev_env)
    assert records[-1]["plugin"] == "demo_plugin"


def test_reload_plugin_unknown_raises(dev_env, monkeypatch):
    calls = _noop_reload(monkeypatch)
    with pytest.raises(ValueError):
        plugin_dev.reload_plugin("missing_plugin")
    with pytest.raises(ValueError):
        plugin_dev.reload_plugin("")
    assert calls["refresh"] == []


def test_scan_once_detects_touched_file(dev_env, monkeypatch):
    calls = _noop_reload(monkeypatch)

    baseline = plugin_dev.scan_once()
    assert baseline["ok"] is True
    assert baseline["reloaded"] is False
    assert baseline["checked"] >= 2

    tool_path = dev_env / "usr" / "plugins" / "demo_plugin" / "tools" / "echo.py"
    tool_path.write_text("# v2 changed\n", encoding="utf-8")

    result = plugin_dev.scan_once()
    assert result["ok"] is True
    assert result["reloaded"] is True
    assert result["plugins"] == ["demo_plugin"]
    assert str(tool_path) in result["changed"]
    assert calls["refresh"] == [["demo_plugin"]]
    assert calls["clear"] == [["demo_plugin"]]

    records = _state_lines(dev_env)
    assert len(records) == 1
    assert records[0]["plugin"] == "demo_plugin"
    assert records[0]["ts"]
    assert records[0]["changed"] == [str(tool_path)]

    # no further change -> no extra reload
    again = plugin_dev.scan_once()
    assert again["reloaded"] is False
    assert len(_state_lines(dev_env)) == 1


def test_scan_once_ignores_bundled_plugins(dev_env, monkeypatch):
    _noop_reload(monkeypatch)
    core = dev_env / "plugins" / "core_plugin"
    (core / "tools").mkdir(parents=True)
    (core / "plugin.yaml").write_text("name: core_plugin\n", encoding="utf-8")
    tool_path = core / "tools" / "x.py"
    tool_path.write_text("# v1\n", encoding="utf-8")

    plugin_dev.scan_once()
    tool_path.write_text("# v2\n", encoding="utf-8")
    result = plugin_dev.scan_once()

    assert result["reloaded"] is False
    assert result["plugins"] == []
    assert _state_lines(dev_env) == []


def test_watcher_starts_only_when_enabled(dev_env, monkeypatch):
    monkeypatch.setenv("A0_PLUGIN_DEV", "1")
    assert plugin_dev.status()["enabled"] is True
    assert plugin_dev.start_watcher() in (True, False)  # may already be running
    thread = plugin_dev._thread
    assert thread is not None and thread.is_alive() and thread.daemon


def test_api_get_and_post(dev_env, monkeypatch):
    from flask import Flask, request

    from api import plugin_reload

    _noop_reload(monkeypatch)
    app = Flask("test_plugin_reload_api")
    handler = plugin_reload.PluginReloadApi(app, threading.Lock())
    assert handler.get_methods() == ["GET", "POST"]

    with app.test_request_context("/api/plugin_reload"):
        status = asyncio.run(handler.process({}, request))
    assert status["enabled"] is False
    assert "watched_plugins" in status

    with app.test_request_context("/api/plugin_reload", method="POST"):
        result = asyncio.run(handler.process({"plugin": "demo_plugin"}, request))
    assert result == {
        "ok": True,
        "plugin": "demo_plugin",
        "reloaded_at": result["reloaded_at"],
    }

    with app.test_request_context("/api/plugin_reload", method="POST"):
        with pytest.raises(ValueError):
            asyncio.run(handler.process({}, request))

    with app.test_request_context("/api/plugin_reload", method="POST"):
        with pytest.raises(ValueError):
            asyncio.run(handler.process({"plugin": "nope"}, request))

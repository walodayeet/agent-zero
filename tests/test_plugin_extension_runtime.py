"""Extension dispatch: telemetry recording and subprocess-runtime routing."""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import extension


@pytest.fixture(autouse=True)
def _fresh_worker_cache():
    extension.invalidate_subprocess_cache()
    yield
    extension.invalidate_subprocess_cache()


class LocalPluginHook:
    def __init__(self, agent=None, **kwargs):
        pass

    async def execute(self, **kwargs):
        return "ok"


LocalPluginHook.__module__ = "usr.plugins.demo_plugin.extensions.python.monologue_end._10_demo"


class SubprocessPluginHook:
    executed = False

    def __init__(self, agent=None, **kwargs):
        pass

    async def execute(self, **kwargs):
        SubprocessPluginHook.executed = True


SubprocessPluginHook.__module__ = "usr.plugins.remote_plugin.extensions.python.monologue_end._10_remote"


@pytest.mark.asyncio
async def test_local_plugin_hook_is_measured(monkeypatch):
    recorded = []
    monkeypatch.setattr(extension, "_get_extension_classes", lambda *a, **k: [LocalPluginHook])
    from helpers import plugin_telemetry

    monkeypatch.setattr(plugin_telemetry, "record", lambda *a, **k: recorded.append((a, k)))

    await extension.call_extensions_async("monologue_end")
    assert recorded and recorded[0][0][0] == "demo_plugin"
    assert recorded[0][1]["error"] is False


@pytest.mark.asyncio
async def test_subprocess_plugin_hook_routes_to_worker(monkeypatch, tmp_path):
    plugin_dir = tmp_path / "remote_plugin"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.yaml").write_text(
        "name: remote_plugin\nruntime: subprocess\ncapabilities:\n  - subprocess\n",
        encoding="utf-8",
    )

    from helpers import plugins, plugin_subprocess, plugin_telemetry

    monkeypatch.setattr(extension, "_get_extension_classes", lambda *a, **k: [])
    monkeypatch.setattr(plugins, "find_plugin_dir", lambda name: str(plugin_dir) if name == "remote_plugin" else None)
    monkeypatch.setattr(extension, "_subprocess_plugins_for_point", lambda point: ["remote_plugin"])
    calls = []

    def fake_call(plugin, point, kwargs=None, timeout=None):
        calls.append((plugin, point))
        return [{"ok": True}]

    monkeypatch.setattr(plugin_subprocess, "call", fake_call)
    monkeypatch.setattr(plugin_telemetry, "record", lambda *a, **k: None)

    await extension.call_extensions_async("monologue_end", payload=1)
    assert calls == [("remote_plugin", "monologue_end")]
    assert SubprocessPluginHook.executed is False


def test_subprocess_plugin_folder_is_not_imported(monkeypatch, tmp_path):
    """Worker plugins must never be imported into the host process."""
    plugin_dir = tmp_path / "usr" / "plugins" / "remote_plugin"
    point_dir = plugin_dir / "extensions" / "python" / "monologue_end"
    point_dir.mkdir(parents=True)
    (point_dir / "_10_remote.py").write_text("raise RuntimeError('imported in host')\n", encoding="utf-8")

    from helpers import plugins, plugin_subprocess, subagents

    monkeypatch.setattr(subagents, "get_paths", lambda *a, **k: [str(point_dir)])
    monkeypatch.setattr(plugins, "find_plugin_dir", lambda name: str(plugin_dir))
    monkeypatch.setattr(plugin_subprocess, "is_subprocess_plugin", lambda path: True)
    monkeypatch.setattr(extension, "_subprocess_extension_folder", extension._subprocess_extension_folder, raising=False)

    imported = []
    monkeypatch.setattr(extension, "_get_extensions", lambda folder: imported.append(folder) or [])

    assert extension._get_extension_classes("monologue_end") == []
    assert imported == []

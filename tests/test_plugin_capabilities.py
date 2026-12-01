"""Plugin authority gate: attribution, grants, audit, shadow vs enforce."""
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import files, plugin_capabilities as caps


@pytest.fixture()
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    monkeypatch.setenv("A0_PLUGIN_GATE", "shadow")
    caps._MANIFEST_CACHE.clear()
    caps._SEEN.clear()
    plugin_dir = tmp_path / "usr" / "plugins" / "demo_plugin"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(
        "name: demo_plugin\ncapabilities:\n  - fs.write.any\n  - llm.call\n",
        encoding="utf-8",
    )
    return tmp_path


def _exec_in_plugin(body: str, plugin: str = "demo_plugin"):
    path = f"/tmp/state/usr/plugins/{plugin}/probe.py"
    namespace = {}
    exec(compile(body, path, "exec"), namespace)
    return namespace


def _audit_lines(base: Path) -> list[dict]:
    path = base / "usr" / "state" / "plugin_audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_plugin_of_path_detects_user_plugins_only():
    assert caps.plugin_of_path("/x/usr/plugins/demo/tools/a.py") == "demo"
    assert caps.plugin_of_path("/x/plugins/_memory/tools/a.py") is None
    assert caps.plugin_of_path("/x/helpers/files.py") is None


def test_frame_attribution_finds_user_plugin(state):
    namespace = _exec_in_plugin(
        "from helpers import plugin_capabilities as c\n"
        "def call():\n    return c.caller_plugin()\n"
    )
    assert namespace["call"]() == "demo_plugin"


def test_legacy_manifest_is_allowed(state):
    plugin_dir = state / "usr" / "plugins" / "old_plugin"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.yaml").write_text("name: old_plugin\n", encoding="utf-8")
    allowed, evidence = caps.check("old_plugin", "fs.write.any")
    assert allowed and evidence == "legacy-manifest"


def test_shadow_mode_audits_denial_without_raising(state):
    namespace = _exec_in_plugin("from helpers import plugin_capabilities as c\nresult = c.require('llm.call')\n")
    assert namespace["result"] is False
    lines = _audit_lines(state)
    assert any(item["decision"] == "deny" and item["capability"] == "llm.call" for item in lines)


def test_enforce_mode_raises_for_missing_grant(state, monkeypatch):
    monkeypatch.setenv("A0_PLUGIN_GATE", "enforce")
    with pytest.raises(caps.PluginCapabilityDenied):
        _exec_in_plugin("from helpers import plugin_capabilities as c\nc.require('fs.write.any')\n")


def test_grant_allows_then_revoke_denies(state, monkeypatch):
    caps.grant("demo_plugin", "llm.call")
    allowed, evidence = caps.check("demo_plugin", "llm.call")
    assert allowed and evidence.startswith("granted")
    caps.revoke("demo_plugin", "llm.call")
    assert caps.check("demo_plugin", "llm.call")[0] is False


def test_undeclared_capability_is_denied(state):
    assert caps.check("demo_plugin", "secrets.read") == (False, "not-declared")


def test_files_write_from_plugin_is_gated(state, monkeypatch):
    target = state.parent / "outside_capability_probe.txt"
    body = (
        "from helpers import files\n"
        f"files.write_file({str(target)!r}, 'data')\n"
    )
    _exec_in_plugin(body)
    assert target.read_text(encoding="utf-8") == "data"  # shadow mode: written
    lines = _audit_lines(state)
    assert any(item["capability"] in ("fs.write.any", "fs.write.workdir") for item in lines), lines

    monkeypatch.setenv("A0_PLUGIN_GATE", "enforce")
    target.unlink()
    with pytest.raises(caps.PluginCapabilityDenied):
        _exec_in_plugin(body)
    assert not target.exists()


def test_llm_gate_from_plugin(state, monkeypatch):
    from helpers import litellm_transport

    monkeypatch.setenv("A0_PLUGIN_GATE", "enforce")
    with pytest.raises(caps.PluginCapabilityDenied):
        _exec_in_plugin(
            "from helpers import litellm_transport as t\n"
            "t._gate_llm_call({'model': 'x/y'})\n"
        )


def test_scaffold_creates_contract(tmp_path):
    from helpers.plugin_scaffold import scaffold

    result = scaffold(
        {
            "name": "demo_scaffold",
            "description": "Demo.",
            "capabilities": ["fs.write.workdir"],
            "tools": ["demo_tool"],
            "hooks": ["monologue_end"],
            "webui": ["message_rendered"],
            "api": ["demo_status"],
        },
        root=tmp_path / "plugins",
    )
    plugin = tmp_path / "plugins" / "demo_scaffold"
    manifest = (plugin / "plugin.yaml").read_text(encoding="utf-8")
    assert "capabilities:" in manifest and "fs.write.workdir" in manifest
    assert (plugin / "tools" / "demo_tool.py").exists()
    assert (plugin / "prompts" / "agent.system.tool.demo_tool.md").exists()
    assert (plugin / "extensions" / "python" / "monologue_end").is_dir()
    assert (plugin / "extensions" / "webui" / "message_rendered").is_dir()
    assert (plugin / "api" / "demo_status.py").exists()
    assert (plugin / "hooks.py").exists()
    assert result["ok"] is True

    with pytest.raises(FileExistsError):
        scaffold({"name": "demo_scaffold"}, root=tmp_path / "plugins")


def test_scaffold_rejects_unknown_capability(tmp_path):
    from helpers.plugin_scaffold import scaffold

    with pytest.raises(ValueError):
        scaffold({"name": "bad_caps", "capabilities": ["root.everything"]}, root=tmp_path)


def test_capability_api_reports_and_grants(state, monkeypatch):
    import asyncio
    import threading

    from flask import Flask, request

    from api import plugin_capabilities as api_module

    monkeypatch.setenv("A0_PLUGIN_GATE", "shadow")
    app = Flask("test_plugin_capabilities_api")
    handler = api_module.PluginCapabilitiesApi(app, threading.Lock())

    with app.test_request_context("/api/plugin_capabilities?plugin=demo_plugin"):
        data = asyncio.run(handler.process({}, request))
    assert data["ok"] and data["plugin"] == "demo_plugin"
    assert {row["capability"] for row in data["capabilities"]} >= {"llm.call", "fs.write.any"}

    with app.test_request_context("/api/plugin_capabilities", method="POST"):
        data = asyncio.run(handler.process({"plugin": "demo_plugin", "grant": ["llm.call"]}, request))
    assert any(row["capability"] == "llm.call" and row["allowed"] for row in data["capabilities"])


def test_denial_is_repairable():
    from helpers.errors import RepairableException

    assert issubclass(caps.PluginCapabilityDenied, RepairableException)


def test_tool_override_collision_is_audited(state):
    core_dir = state / "tools"
    core_dir.mkdir()
    (core_dir / "response.py").write_text("# core\n", encoding="utf-8")
    plugin_tools = state / "usr" / "plugins" / "demo_plugin" / "tools"
    plugin_tools.mkdir()
    (plugin_tools / "response.py").write_text("# override\n", encoding="utf-8")

    assert caps.audit_tool_overrides("demo_plugin", str(state / "usr" / "plugins" / "demo_plugin")) == ["response"]
    assert any(
        item["capability"] == "tools.override" and item["target"] == "response"
        for item in _audit_lines(state)
    )


def test_infer_capabilities_suggests_from_sources(state):
    plugin = state / "usr" / "plugins" / "demo_plugin"
    (plugin / "helpers").mkdir()
    (plugin / "helpers" / "http.py").write_text(
        "import subprocess\nfrom litellm import completion\n", encoding="utf-8"
    )
    suggestion = caps.infer_capabilities(str(plugin))
    assert "subprocess" in suggestion["suggested"]
    assert "llm.call" in suggestion["suggested"]


def test_capability_diff_lists_pending_grants(state):
    diff = caps.capability_diff("demo_plugin")
    assert diff["declared"] == ["fs.write.any", "llm.call"]
    assert diff["new"] == ["fs.write.any", "llm.call"]
    assert diff["legacy_manifest"] is False

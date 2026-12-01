"""Plugin conformance checks, testing fakes and CLI exit codes."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import cache, files
from helpers import plugin_conformance as conformance
from helpers import plugin_testing

SCRIPT_PATH = PROJECT_ROOT / "scripts" / "plugin_conformance.py"


def _load_cli_module():
    spec = importlib.util.spec_from_file_location("plugin_conformance_cli", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def base(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    cache.clear("*(plugins)*")
    cache.clear("*(extensions)*")
    yield tmp_path
    cache.clear("*(plugins)*")
    cache.clear("*(extensions)*")


def _write_plugin(
    base: Path,
    name: str = "demo_plugin",
    *,
    manifest: str | None = None,
    tool_prompt: bool = True,
    hook_point: str = "monologue_end",
    readme: bool = True,
    extra: dict[str, str] | None = None,
) -> Path:
    root = base / "usr" / "plugins" / name
    (root / "tools").mkdir(parents=True)
    (root / "prompts").mkdir()
    (root / "hooks.py").write_text(
        "def install():\n    return None\n\n\ndef uninstall():\n    return None\n",
        encoding="utf-8",
    )
    (root / "plugin.yaml").write_text(
        manifest
        or (
            f"name: {name}\n"
            "version: 0.1.0\n"
            "description: demo plugin\n"
            "capabilities:\n"
            "  - fs.write.workdir\n"
        ),
        encoding="utf-8",
    )
    (root / "tools" / "greet.py").write_text(
        "from helpers.tool import Response, Tool\n\n"
        "class GreetTool(Tool):\n"
        "    async def execute(self, **kwargs):\n"
        "        return Response(message='hi')\n",
        encoding="utf-8",
    )
    if tool_prompt:
        (root / "prompts" / "agent.system.tool.greet.md").write_text(
            "### greet\nSay hi.\n", encoding="utf-8"
        )
    hook_dir = root / "extensions" / "python" / hook_point
    hook_dir.mkdir(parents=True)
    (hook_dir / "_10_demo.py").write_text(
        '"""Demo hook."""\n\n'
        "from helpers.extension import Extension\n\n\n"
        "class DemoHook(Extension):\n"
        "    async def execute(self, **kwargs):\n"
        "        return 'ran'\n",
        encoding="utf-8",
    )
    seam_dir = root / "extensions" / "webui" / "initFw_end"
    seam_dir.mkdir(parents=True)
    (seam_dir / "demo.js").write_text("export default function () {}\n", encoding="utf-8")
    if readme:
        (root / "README.md").write_text("# demo\n", encoding="utf-8")
    for relative, content in (extra or {}).items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _check(report: dict, check_id: str) -> dict:
    return next(check for check in report["checks"] if check["id"] == check_id)


def test_good_plugin_passes(base):
    _write_plugin(base)
    report = conformance.run("demo_plugin")

    assert report["plugin"] == "demo_plugin"
    assert report["ok"] is True
    assert [check["id"] for check in report["checks"]] == [
        "manifest",
        "capabilities",
        "lifecycle",
        "tools",
        "hooks",
        "webui",
        "hygiene",
    ]
    assert all(check["status"] in {"pass", "warn"} for check in report["checks"])
    assert _check(report, "tools")["status"] == "pass"
    assert _check(report, "hooks")["status"] == "pass"
    assert _check(report, "webui")["status"] == "pass"


def test_unknown_capability_fails(base):
    _write_plugin(
        base,
        manifest=(
            "name: demo_plugin\nversion: 0.1.0\ncapabilities:\n"
            "  - fs.write.workdir\n  - teleport.users\n"
        ),
    )
    report = conformance.run("demo_plugin")

    assert report["ok"] is False
    check = _check(report, "capabilities")
    assert check["status"] == "fail"
    assert "teleport.users" in check["detail"]


def test_legacy_manifest_warns(base):
    _write_plugin(base, manifest="name: demo_plugin\nversion: 0.1.0\n")
    report = conformance.run("demo_plugin")

    assert report["ok"] is True
    assert _check(report, "capabilities")["status"] == "warn"
    assert "legacy" in _check(report, "capabilities")["detail"]


def test_missing_tool_prompt_fails(base):
    _write_plugin(base, tool_prompt=False)
    report = conformance.run("demo_plugin")

    assert report["ok"] is False
    check = _check(report, "tools")
    assert check["status"] == "fail"
    assert "no agent.system.tool" in check["detail"]


def test_broken_tool_module_fails(base):
    _write_plugin(base, extra={"tools/broken.py": "def nope(:\n"})
    report = conformance.run("demo_plugin")

    assert report["ok"] is False
    assert "broken.py" in _check(report, "tools")["detail"]


def test_unknown_hook_point_warns(base):
    _write_plugin(base, hook_point="not_a_real_point")
    report = conformance.run("demo_plugin")

    check = _check(report, "hooks")
    assert check["status"] == "warn"
    assert "not_a_real_point" in check["detail"]


def test_unknown_webui_seam_warns(base):
    _write_plugin(base, extra={"extensions/webui/not_a_seam/demo.js": "export default () => {}\n"})
    report = conformance.run("demo_plugin")

    assert report["ok"] is True
    check = _check(report, "webui")
    assert check["status"] == "warn"
    assert "not_a_seam" in check["detail"]


def test_hygiene_flags_secret_and_missing_readme(base):
    _write_plugin(base, readme=False, extra={".env": "TOKEN=1\n"})
    report = conformance.run("demo_plugin")

    assert report["ok"] is False
    detail = _check(report, "hygiene")["detail"]
    assert ".env" in detail
    assert "README.md" in detail


def test_budget_check_warns_when_enabled(base, monkeypatch):
    monkeypatch.setenv("A0_CONFORMANCE_BUDGET_MS", "0")
    _write_plugin(base)
    report = conformance.run("demo_plugin")

    assert report["ok"] is True
    check = _check(report, "budget")
    assert check["status"] == "warn"
    assert "DemoHook" in check["detail"]


def test_missing_plugin_raises(base):
    with pytest.raises(FileNotFoundError):
        conformance.run("ghost_plugin")


def test_run_hook_executes_plugin_extension(base):
    _write_plugin(base)
    results = plugin_testing.run_hook("demo_plugin", "monologue_end", iteration=1)

    assert len(results) == 1
    assert results[0]["class"] == "DemoHook"
    assert results[0]["ok"] is True
    assert results[0]["result"] == "ran"


def test_run_hook_captures_extension_errors(base):
    _write_plugin(base)
    hook = base / "usr" / "plugins" / "demo_plugin" / "extensions" / "python" / "monologue_end"
    (hook / "_10_demo.py").write_text(
        "from helpers.extension import Extension\n\n\n"
        "class DemoHook(Extension):\n"
        "    async def execute(self, **kwargs):\n"
        "        raise RuntimeError('boom')\n",
        encoding="utf-8",
    )
    results = plugin_testing.run_hook("demo_plugin", "monologue_end")

    assert len(results) == 1
    assert results[0]["ok"] is False
    assert "boom" in results[0]["error"]


def test_fake_agent_and_loop_data():
    agent = plugin_testing.fake_agent()
    assert agent.context.id
    agent.context.log.log(type="info", content="hi")
    assert agent.context.log.records[-1]["content"] == "hi"
    assert agent.read_prompt("x.md") == ""
    assert agent.parse_prompt("x.md") == ""

    loop_data = plugin_testing.fake_loop_data()
    assert loop_data.iteration == 0
    assert loop_data.history_output.output_langchain() == ""
    assert loop_data.user_message.message == ""


def test_cli_exit_codes(base, capsys):
    cli = _load_cli_module()
    _write_plugin(base)

    assert cli.main(["demo_plugin"]) == 0
    assert "ok" in capsys.readouterr().out

    assert cli.main(["demo_plugin", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True

    root = base / "usr" / "plugins" / "demo_plugin"
    (root / "tools" / "greet.py").unlink()
    (root / "tools" / "broken.py").write_text("def nope(:\n", encoding="utf-8")
    assert cli.main(["demo_plugin"]) == 1

    assert cli.main(["missing_plugin"]) == 1
    assert "plugin not found" in capsys.readouterr().err

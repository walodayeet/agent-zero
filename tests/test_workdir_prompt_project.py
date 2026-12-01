"""The workdir the prompt names must match the directory the shell actually uses.

`agent.system.main.tips.md` renders `{{workdir_path}}` from
`prompts/agent.system.main.tips.py`. That plugin used to ignore the chat's
project and always emit `settings.workdir_path`, so project chats were told to
write to the global workdir while `code_execution_tool.ensure_cwd()` put the
shell in the project folder. Measured consequence: three chats in the Personal
project wrote 1798 files into `usr/workdir` and nothing into their own workspace.
"""

import importlib.util
import sys
import types
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import projects


def _plugin():
    path = PROJECT_ROOT / "prompts" / "agent.system.main.tips.py"
    spec = importlib.util.spec_from_file_location("_workdir_tips_plugin", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_project_chat_is_told_to_use_the_project_folder(monkeypatch) -> None:
    module = _plugin()
    monkeypatch.setattr(projects, "get_context_project_name", lambda ctx: "Personal")
    monkeypatch.setattr(
        projects, "get_project_folder", lambda name: f"/install/usr/projects/{name}"
    )
    agent = types.SimpleNamespace(context=types.SimpleNamespace(id="ctx"))

    variables = module.WorkdirPath().get_variables("agent.system.main.tips.md", _agent=agent)

    assert variables["workdir_path"].endswith("/usr/projects/Personal")


def test_non_project_chat_keeps_the_configured_workdir(monkeypatch) -> None:
    module = _plugin()
    monkeypatch.setattr(projects, "get_context_project_name", lambda ctx: None)
    agent = types.SimpleNamespace(context=types.SimpleNamespace(id="ctx"))

    variables = module.WorkdirPath().get_variables("agent.system.main.tips.md", _agent=agent)

    from helpers import settings

    assert variables["workdir_path"] == settings.get_settings_for_prompt()["workdir_path"]


def test_missing_agent_still_renders(monkeypatch) -> None:
    """Prompt rendering also happens without an agent; it must not raise."""
    module = _plugin()
    monkeypatch.setattr(projects, "get_context_project_name", lambda ctx: "Personal")

    variables = module.WorkdirPath().get_variables("agent.system.main.tips.md")

    assert variables["workdir_path"]


def test_project_lookup_failure_falls_back_instead_of_raising(monkeypatch) -> None:
    module = _plugin()

    def boom(_ctx):
        raise RuntimeError("project store unavailable")

    monkeypatch.setattr(projects, "get_context_project_name", boom)
    agent = types.SimpleNamespace(context=types.SimpleNamespace(id="ctx"))

    variables = module.WorkdirPath().get_variables("agent.system.main.tips.md", _agent=agent)

    assert variables["workdir_path"]

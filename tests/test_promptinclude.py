from types import SimpleNamespace

import pytest
from helpers import files, runtime

from plugins._promptinclude.extensions.python.system_prompt import _16_promptinclude
from plugins._promptinclude.helpers.scanner import scan_promptinclude_files


def test_scanner_ignores_empty_matching_files(tmp_path) -> None:
    (tmp_path / "empty.promptinclude.md").write_text(" \n", encoding="utf-8")

    assert scan_promptinclude_files(str(tmp_path)) == {
        "files": [],
        "skipped_count": 0,
    }


@pytest.mark.asyncio
async def test_promptinclude_stays_discoverable_without_matching_files(
    monkeypatch, tmp_path
) -> None:
    class Agent:
        context = SimpleNamespace()

        def read_prompt(self, name, **kwargs):
            assert name == "agent.system.promptinclude.md"
            return f"{kwargs['name_pattern']}|{kwargs['includes']}"

    def no_dispatch(*args, **kwargs):
        raise AssertionError("Prompt inclusion must scan locally")

    monkeypatch.setattr(
        _16_promptinclude.plugins,
        "get_plugin_config",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        _16_promptinclude, "_resolve_workdir", lambda _agent: str(tmp_path)
    )
    monkeypatch.setattr(
        runtime, "call_development_function", no_dispatch
    )

    system_prompt: list[str] = []
    await _16_promptinclude.PromptInclude(Agent()).execute(
        system_prompt=system_prompt
    )

    assert system_prompt == ["*.promptinclude.md|"]


def test_scanner_skips_framework_agents_docs_and_alias(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    (tmp_path / "AGENTS.md").write_text("framework doc", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("project doc", encoding="utf-8")
    alias = project / "alias"
    alias.mkdir()
    (alias / "AGENTS.md").symlink_to(tmp_path / "AGENTS.md")

    result = scan_promptinclude_files(str(tmp_path), name_pattern="AGENTS.md")

    assert [entry["content"] for entry in result["files"]] == ["project doc"]
    assert result["skipped_count"] == 0


def test_scanner_rechecks_protection_when_symlink_target_changes(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    (tmp_path / "AGENTS.md").write_text("framework doc", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    doc = project / "AGENTS.md"
    doc.write_text("project doc", encoding="utf-8")

    first = scan_promptinclude_files(str(tmp_path), name_pattern="AGENTS.md")
    assert [entry["content"] for entry in first["files"]] == ["project doc"]

    doc.unlink()
    doc.symlink_to(tmp_path / "AGENTS.md")

    second = scan_promptinclude_files(str(tmp_path), name_pattern="AGENTS.md")
    assert second["files"] == []


def test_scanner_reflects_protected_symlink_retarget(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    (tmp_path / "AGENTS.md").write_text("framework doc", encoding="utf-8")
    ordinary = tmp_path / "ordinary.md"
    ordinary.write_text("ordinary doc", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    alias = project / "include.md"
    alias.symlink_to(tmp_path / "AGENTS.md")

    first = scan_promptinclude_files(str(tmp_path), name_pattern="*.md")
    assert [entry["content"] for entry in first["files"]] == ["ordinary doc"]

    alias.unlink()
    alias.symlink_to(ordinary)

    second = scan_promptinclude_files(str(tmp_path), name_pattern="*.md")
    assert [entry["content"] for entry in second["files"]] == [
        "ordinary doc",
        "ordinary doc",
    ]
    assert str(alias) in [entry["path"] for entry in second["files"]]

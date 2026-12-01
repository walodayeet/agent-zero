import json
from pathlib import Path

import pytest

from scripts import mcp_register


ENTRY = {"command": "/venv/python", "args": ["/repo/scripts/a0_mcp_server.py"], "cwd": "/repo"}


def test_a0_updates_the_json_string_and_keeps_other_settings(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"other_setting": 1, "mcp_servers": '{"mcpServers": {}}'}))

    mcp_register.register_a0(settings, ENTRY)

    data = json.loads(settings.read_text())
    assert data["other_setting"] == 1
    servers = json.loads(data["mcp_servers"])["mcpServers"]
    assert servers["a0-tools"]["command"] == "/venv/python"


def test_a0_keeps_a_backup(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"mcp_servers": '{"mcpServers": {}}'}))
    mcp_register.register_a0(settings, ENTRY)
    assert list(tmp_path.glob("settings.json.bak-*"))


def test_a0_dry_run_writes_nothing(tmp_path):
    settings = tmp_path / "settings.json"
    original = json.dumps({"mcp_servers": '{"mcpServers": {}}'})
    settings.write_text(original)
    assert "would" in mcp_register.register_a0(settings, ENTRY, dry_run=True)
    assert settings.read_text() == original


def test_omp_adds_the_server_without_cwd(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    mcp_register.register_omp(path, ENTRY)
    servers = json.loads(path.read_text())["mcpServers"]
    assert set(servers) == {"other", "a0-tools"}
    assert "cwd" not in servers["a0-tools"]


def test_hermes_text_insert_keeps_comments_and_key_order(tmp_path):
    yaml = pytest.importorskip("yaml")
    path = tmp_path / "config.yaml"
    path.write_text(
        "# top comment\n"
        "model:\n"
        "  default: x  # inline comment\n"
        "mcp_servers:\n"
        "  keep:\n"
        "    command: k\n"
    )
    mcp_register.register_hermes(path, ENTRY)
    text = path.read_text()
    assert "# top comment" in text and "# inline comment" in text
    data = yaml.safe_load(text)
    assert data["model"]["default"] == "x"
    assert set(data["mcp_servers"]) == {"keep", "a0-tools"}


def test_hermes_insert_creates_the_block_when_absent(tmp_path):
    yaml = pytest.importorskip("yaml")
    path = tmp_path / "config.yaml"
    path.write_text("# only a comment\nmodel:\n  default: x\n")
    mcp_register.register_hermes(path, ENTRY)
    text = path.read_text()
    assert "# only a comment" in text
    assert "a0-tools" in yaml.safe_load(text)["mcp_servers"]


def test_hermes_is_idempotent(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("mcp_servers:\n  keep:\n    command: k\n")
    mcp_register.register_hermes(path, ENTRY)
    first = path.read_text()
    assert "already registered" in mcp_register.register_hermes(path, ENTRY)
    assert path.read_text() == first


def test_default_only_skips_hermes(tmp_path, monkeypatch, capsys):
    import sys as _sys

    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"mcp_servers": '{"mcpServers": {}}'}))
    omp = tmp_path / "mcp.json"
    omp.write_text(json.dumps({"mcpServers": {}}))
    hermes = tmp_path / "config.yaml"
    hermes.write_text("model:\n  default: x\n")

    monkeypatch.setattr(
        _sys, "argv",
        ["mcp_register.py", "--a0", str(settings), "--omp", str(omp), "--hermes", str(hermes)],
    )
    mcp_register.main()
    assert "skipped (not in --only)" in capsys.readouterr().out
    assert "mcp_servers" not in hermes.read_text()


def test_hermes_rejects_a_non_mapping_section(tmp_path):
    yaml = pytest.importorskip("yaml")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"mcp_servers": "not-a-mapping"}))
    with pytest.raises(ValueError):
        mcp_register.register_hermes(path, ENTRY)

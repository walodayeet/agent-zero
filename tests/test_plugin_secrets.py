"""Scoped plugin secret access."""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import files, plugin_capabilities as caps
from helpers import plugin_secrets


@pytest.fixture()
def plugin(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    monkeypatch.setenv("A0_PLUGIN_GATE", "shadow")
    caps._MANIFEST_CACHE.clear()
    root = tmp_path / "usr" / "plugins" / "demo_secrets"
    root.mkdir(parents=True)
    (root / "plugin.yaml").write_text(
        "name: demo_secrets\ncapabilities:\n  - secrets.read\nsecrets:\n"
        "  - alias: openai\n    key: OPENAI_API_KEY\n  - slack=SLACK_TOKEN\n",
        encoding="utf-8",
    )
    return root


class FakeManager:
    def load_secrets(self):
        return {"OPENAI_API_KEY": "sk-test", "SLACK_TOKEN": "xoxb-1", "OTHER": "no"}


def test_declared_aliases_parse(plugin):
    assert plugin_secrets.declared("demo_secrets") == {
        "openai": "OPENAI_API_KEY",
        "slack": "SLACK_TOKEN",
    }
    assert plugin_secrets.available("demo_secrets") == ["openai", "slack"]


def test_resolve_returns_value(plugin, monkeypatch):
    from helpers import secrets

    monkeypatch.setattr(secrets, "get_default_secrets_manager", lambda: FakeManager())
    assert plugin_secrets.resolve("demo_secrets", "openai") == "sk-test"
    assert plugin_secrets.resolve("demo_secrets", "slack") == "xoxb-1"


def test_undeclared_alias_is_refused(plugin, monkeypatch):
    from helpers import secrets

    monkeypatch.setattr(secrets, "get_default_secrets_manager", lambda: FakeManager())
    with pytest.raises(KeyError):
        plugin_secrets.resolve("demo_secrets", "OTHER")


def test_missing_alias_is_refused(plugin, monkeypatch):
    from helpers import secrets

    monkeypatch.setattr(secrets, "get_default_secrets_manager", lambda: FakeManager())
    with pytest.raises(KeyError):
        plugin_secrets.resolve("demo_secrets", "missing")


def test_masked_never_returns_values(plugin, monkeypatch):
    from helpers import secrets

    monkeypatch.setattr(secrets, "get_default_secrets_manager", lambda: FakeManager())
    payload = plugin_secrets.masked("demo_secrets")
    assert "sk-test" not in str(payload)
    assert {row["alias"]: row["set"] for row in payload["secrets"]} == {"openai": True, "slack": True}

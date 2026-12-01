"""Per-agent system prompt cache: stable inputs reuse, real changes invalidate."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import files, prompt_cache


class Agent:
    def __init__(self, base):
        self.config = SimpleNamespace(profile="agent0", knowledge_subdirs=["custom"])
        self.context = type(
            "Ctx",
            (),
            {
                "id": "ctx1",
                "data": {"keep": "value"},
                "get_data": lambda self, key, default=None: self.data.get(key, default),
            },
        )()
        self.data = {}
        self.agent_name = "A0"

    def get_data(self, key, default=None):
        return self.data.get(key, default)

    def set_data(self, key, value):
        self.data[key] = value


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "agent.system.main.md").write_text("hi", encoding="utf-8")
    (tmp_path / "usr" / "settings.json").parent.mkdir(parents=True)
    (tmp_path / "usr" / "settings.json").write_text("{}", encoding="utf-8")
    (tmp_path / "usr" / "secrets.env").write_text("A=1\n", encoding="utf-8")
    (tmp_path / "usr" / "workdir").mkdir(parents=True)
    monkeypatch.setenv("A0_PROMPT_CACHE", "1")
    return tmp_path


def test_fingerprint_stable_and_epoch_sensitive(sandbox):
    agent = Agent(sandbox)
    first = prompt_cache.fingerprint(agent)
    assert first == prompt_cache.fingerprint(agent)
    prompt_cache.bump_epoch()
    assert prompt_cache.fingerprint(agent) != first


def test_prompt_file_change_invalidates(sandbox):
    agent = Agent(sandbox)
    first = prompt_cache.fingerprint(agent)
    path = sandbox / "prompts" / "agent.system.main.md"
    path.write_text("changed", encoding="utf-8")
    import os, time
    os.utime(path, (time.time() + 5, time.time() + 5))
    assert prompt_cache.fingerprint(agent) != first


def test_behavior_and_promptinclude_changes_invalidate(sandbox, monkeypatch):
    from helpers import settings

    monkeypatch.setattr(
        settings,
        "get_settings_for_prompt",
        lambda: {"workdir_path": str(sandbox / "usr" / "workdir")},
    )
    agent = Agent(sandbox)
    # behavior.md path resolution goes through the memory subdir helper
    behavior = sandbox / "usr" / "memory" / "behavior.md"
    behavior.parent.mkdir(parents=True)
    behavior.write_text("rule", encoding="utf-8")
    monkeypatch.setattr(
        "plugins._behavior_adjustment.extensions.python.system_prompt._20_behavior_prompt.get_custom_rules_file",
        lambda agent: str(behavior),
        raising=False,
    )
    first = prompt_cache.fingerprint(agent)
    behavior.write_text("rule changed", encoding="utf-8")
    import os, time
    os.utime(behavior, (time.time() + 5, time.time() + 5))
    assert prompt_cache.fingerprint(agent) != first

    include = sandbox / "usr" / "workdir" / "x.promptinclude.md"
    include.write_text("ctx", encoding="utf-8")
    before = prompt_cache.fingerprint(agent)
    include.write_text("ctx2", encoding="utf-8")
    os.utime(include, (time.time() + 5, time.time() + 5))
    assert prompt_cache.fingerprint(agent) != before


def test_runtime_bookkeeping_does_not_invalidate(sandbox):
    agent = Agent(sandbox)
    first = prompt_cache.fingerprint(agent)
    agent.context.data.update(
        {"a0_time_gap_last": 123.0, "message_queue_seq": 7, "turn_journal_incomplete": True}
    )
    assert prompt_cache.fingerprint(agent) == first
    agent.context.data["project"] = "my-project"
    assert prompt_cache.fingerprint(agent) != first

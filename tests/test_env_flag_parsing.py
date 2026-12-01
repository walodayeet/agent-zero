"""Boolean env vars must accept the usual spellings.

Three call sites used `os.environ.get(key, "0") == "1"`, so `KEY=true` (the obvious
spelling) silently behaved as OFF — notably `A0_LAZY_CHATS`.
"""

import pytest

from helpers.dotenv import env_flag


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "True", "yes", "on", " 1 "])
def test_truthy_spellings_enable(monkeypatch, raw):
    monkeypatch.setenv("A0_TEST_FLAG", raw)
    assert env_flag("A0_TEST_FLAG") is True


@pytest.mark.parametrize("raw", ["0", "false", "FALSE", "no", "off", ""])
def test_falsey_spellings_disable(monkeypatch, raw):
    monkeypatch.setenv("A0_TEST_FLAG", raw)
    assert env_flag("A0_TEST_FLAG") is False


def test_unset_uses_the_default(monkeypatch):
    monkeypatch.delenv("A0_TEST_FLAG", raising=False)
    assert env_flag("A0_TEST_FLAG") is False
    assert env_flag("A0_TEST_FLAG", default=True) is True


def test_unrecognised_value_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("A0_TEST_FLAG", "maybe")
    assert env_flag("A0_TEST_FLAG") is False
    assert env_flag("A0_TEST_FLAG", default=True) is True


def test_lazy_chat_call_sites_use_the_parser():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for relative in (
        "helpers/state_snapshot.py",
        "plugins/_a0_connector/api/v1/chats_list.py",
        "initialize.py",
    ):
        source = (root / relative).read_text(encoding="utf-8")
        assert 'A0_LAZY_CHATS", "0") == "1"' not in source, relative
        assert 'env_flag("A0_LAZY_CHATS")' in source, relative

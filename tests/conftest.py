"""Shared test fixtures."""

import os

import pathlib

import pytest

import os as _os

# Prompt/tool caches are process-wide in production; tests build synthetic
# agents whose prompts do not derive from files, so keep them isolated.
_os.environ.setdefault("A0_PROMPT_CACHE", "0")

_PLAYWRIGHT_ENV_KEY = "PLAYWRIGHT_BROWSERS_PATH"


@pytest.fixture(scope="session", autouse=True)
def _repo_playwright_browsers():
    """Use the repo browser cache installed by the bare-metal installer.

    Without it the DOM tests would have to be pointed at the cache by hand on
    hosts that do not symlink it into the Playwright default location.
    """
    if os.environ.get(_PLAYWRIGHT_ENV_KEY):
        return
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidate = os.path.join(repo_root, "tmp", "playwright")
    if os.path.isdir(candidate):
        os.environ[_PLAYWRIGHT_ENV_KEY] = candidate


@pytest.fixture(scope="session", autouse=True)
def _isolated_lcm_writes():
    """Never let test turns write into the user's a0_lcm database."""
    import os

    previous = os.environ.get("A0_LCM_DISABLE_WRITES")
    os.environ["A0_LCM_DISABLE_WRITES"] = "1"
    yield
    if previous is None:
        os.environ.pop("A0_LCM_DISABLE_WRITES", None)
    else:
        os.environ["A0_LCM_DISABLE_WRITES"] = previous


@pytest.fixture(autouse=True)
def isolated_chat_storage(tmp_path_factory, monkeypatch):
    """Point chat persistence at a tmp dir so tests never write usr/chats.

    Tests that redirect ``CHATS_FOLDER`` themselves keep their own behaviour:
    the redirection applies only while the live folder is in force.
    """
    from helpers import persist_chat

    # Session-scoped location: creating these under tmp_path would add stray
    # directories to tests that list their own tmp_path.
    root = tmp_path_factory.mktemp("chats-isolation")
    root.mkdir(parents=True, exist_ok=True)
    live_folder = persist_chat.CHATS_FOLDER
    real_get_path = persist_chat._get_chat_file_path
    real_index_path = persist_chat._chat_index_path

    def _get_chat_file_path(ctxid):
        if persist_chat.CHATS_FOLDER != live_folder:
            return real_get_path(ctxid)
        return str(root / ctxid / "chat.json")

    def _chat_index_path():
        folder = persist_chat.CHATS_FOLDER
        if folder != live_folder:
            # A test that redirects the chats folder gets its index inside it;
            # falling back to the real path would write rows into the user's
            # live sidebar (this is how the scheduler fixtures leaked).
            return str(pathlib.Path(folder) / ".a0_chat_index.json")
        return str(root / ".a0_chat_index.json")

    monkeypatch.setattr(persist_chat, "_get_chat_file_path", _get_chat_file_path)
    monkeypatch.setattr(persist_chat, "_chat_index_path", _chat_index_path)
    monkeypatch.setattr(persist_chat, "_INDEX_META_CACHE", None)
    yield root


@pytest.fixture(scope="session", autouse=True)
def _isolated_turn_metrics(tmp_path_factory):
    """Never append synthetic turns to the live usr/metrics/turns.jsonl.

    Tests spin up agents outside a chat context; without this redirection their
    turns land in the user's metrics with empty context ids and millisecond
    durations, skewing every latency audit.
    """
    import os

    target = tmp_path_factory.mktemp("metrics") / "turns.jsonl"
    previous = os.environ.get("A0_TURN_METRICS_FILE")
    os.environ["A0_TURN_METRICS_FILE"] = str(target)
    yield target
    if previous is None:
        os.environ.pop("A0_TURN_METRICS_FILE", None)
    else:
        os.environ["A0_TURN_METRICS_FILE"] = previous


@pytest.fixture(autouse=True)
def _restore_playwright_browsers_path():
    """Production code may point the Playwright cache at the A0 runtime dir.

    That mutation is process-global, so a test that exercises the install path with
    patched directories would otherwise leave later browser tests looking at a
    temporary directory.
    """
    original = os.environ.get(_PLAYWRIGHT_ENV_KEY)
    yield
    if original is None:
        os.environ.pop(_PLAYWRIGHT_ENV_KEY, None)
    else:
        os.environ[_PLAYWRIGHT_ENV_KEY] = original


@pytest.fixture(autouse=True)
def _isolated_turn_journal(tmp_path_factory, monkeypatch):
    """Turn journals also live under usr/chats/<id>/; keep tests out of the live tree."""
    from helpers import turn_journal

    root = tmp_path_factory.mktemp("journal-isolation")
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        turn_journal, "_path", lambda ctxid: root / ctxid / "turn-journal.jsonl"
    )
    return root

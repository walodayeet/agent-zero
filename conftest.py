import os
import sys
from pathlib import Path

import pytest

# Keep file-discovered API/socket handlers out of pytest collection. pytest
# prepends test dirs to sys.path, so api/plugins.py shadows the plugins namespace
# package, and socket handlers named like tests must not be collected either.
collect_ignore_glob = ["api/*_test.py", "plugins/*/api/test_*.py", "socket/test_*.py", "plugins/*/socket/test_*.py"]

_tests = str(Path(__file__).resolve().parent / "tests")
if _tests not in sys.path:
    sys.path.append(_tests)


# --- ported from the fork: tests must never touch the live usr/ tree ---------

_PLAYWRIGHT_ENV_KEY = "PLAYWRIGHT_BROWSERS_PATH"


@pytest.fixture(scope="session", autouse=True)
def _repo_playwright_browsers():
    """Use the repo browser cache installed by the bare-metal installer."""
    if os.environ.get(_PLAYWRIGHT_ENV_KEY):
        return
    repo_root = os.path.dirname(os.path.abspath(__file__))
    candidate = os.path.join(repo_root, "tmp", "playwright")
    if os.path.isdir(candidate):
        os.environ[_PLAYWRIGHT_ENV_KEY] = candidate


@pytest.fixture(scope="session", autouse=True)
def _isolated_lcm_writes():
    """Never let test turns write into the user's a0_lcm database."""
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
            return str(Path(folder) / ".a0_chat_index.json")
        return str(root / ".a0_chat_index.json")

    monkeypatch.setattr(persist_chat, "_get_chat_file_path", _get_chat_file_path)
    monkeypatch.setattr(persist_chat, "_chat_index_path", _chat_index_path)
    monkeypatch.setattr(persist_chat, "_INDEX_META_CACHE", None)
    yield root


@pytest.fixture(scope="session", autouse=True)
def _isolated_turn_metrics(tmp_path_factory):
    """Never append synthetic turns to the live metrics file."""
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
    """Undo process-global Playwright cache mutations from install-path tests."""
    original = os.environ.get(_PLAYWRIGHT_ENV_KEY)
    yield
    if original is None:
        os.environ.pop(_PLAYWRIGHT_ENV_KEY, None)
    else:
        os.environ[_PLAYWRIGHT_ENV_KEY] = original


@pytest.fixture(autouse=True)
def _isolated_turn_journal(tmp_path_factory, monkeypatch):
    """Turn journals live under usr/chats/<id>/; keep tests out of the live tree.

    The parent directory is created up front: `turn_journal.append` silently
    no-ops when the chat folder is missing (that guard stops a deleted chat from
    being resurrected), so a fixture that only patched `_path` would drop every
    write and leave heal tests asserting against an empty journal.
    """
    from helpers import turn_journal

    root = tmp_path_factory.mktemp("journal-isolation")
    root.mkdir(parents=True, exist_ok=True)

    def _isolated_path(ctxid):
        folder = root / ctxid
        folder.mkdir(parents=True, exist_ok=True)
        return folder / "turn-journal.jsonl"

    monkeypatch.setattr(turn_journal, "_path", _isolated_path)
    return root

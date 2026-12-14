"""Windows Document Query must refuse before importing the POSIX sandbox.

The native document worker only exists on Linux x86-64. On other hosts the
store must raise ``DocumentSandboxUnavailable`` without importing
``helpers.sandbox`` / the plugin sandbox worker, so the tool handler can return
its guidance message instead of failing at import time.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins._document_query.helpers import document_query as document_query_module
from plugins._document_query.helpers.document_query import (
    DocumentQueryStore,
    DocumentSandboxUnavailable,
    use_native_document_worker,
)


def test_native_worker_predicate_is_false_without_geteuid(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delattr(os, "geteuid", raising=False)

    assert use_native_document_worker() is False


def test_store_refuses_without_importing_sandbox(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delattr(os, "geteuid", raising=False)
    monkeypatch.setattr(document_query_module, "_load_config", lambda agent: {})

    with pytest.raises(DocumentSandboxUnavailable):
        DocumentQueryStore(object())


def test_cold_import_does_not_load_posix_sandbox():
    """A fresh interpreter must import the tool without the POSIX sandbox."""
    root = Path(__file__).resolve().parents[1]
    script = r"""
import sys
BLOCK = {"fcntl", "termios", "pwd", "grp", "pty"}
class Blocker:
    def find_spec(self, name, path=None, target=None):
        if name in BLOCK:
            raise ModuleNotFoundError(f"No module named {name!r}")
sys.meta_path.insert(0, Blocker())
import helpers.document_query
import plugins._document_query.helpers.query_handler
print("IMPORT-OK", "helpers.sandbox" in sys.modules)
"""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=90,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert "IMPORT-OK False" in proc.stdout


def test_tool_returns_guidance_without_prepare_or_fetch(monkeypatch):
    from plugins._document_query.helpers import document_query as dq
    from plugins._document_query.helpers.query_handler import DocumentQueryTool

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delattr(os, "geteuid", raising=False)
    monkeypatch.setattr(dq, "_load_config", lambda agent: {})

    events: list[str] = []

    async def fail_prepare(self):
        events.append("prepare")
        raise AssertionError("prepare must not run without a supported sandbox")

    monkeypatch.setattr(dq.DocumentQueryStore, "prepare", fail_prepare)
    monkeypatch.setattr(
        dq, "fetch_public_resource", lambda *args, **kwargs: events.append("fetch")
    )

    class _Log:
        def log(self, **kwargs):
            return kwargs

    class _Agent:
        def __init__(self):
            self.config = SimpleNamespace(profile="default")
            self.context = SimpleNamespace(
                log=_Log(),
                get_data=lambda *args, **kwargs: None,
                set_data=lambda *args, **kwargs: None,
            )

        def read_prompt(self, name, **kwargs):
            return f"{name}: {kwargs}"

    tool = DocumentQueryTool(
        agent=_Agent(),
        name="document_query",
        method="execute",
        args={"document": "sample.txt"},
        message="",
        loop_data=None,
    )
    tool.log = SimpleNamespace(update=lambda **kwargs: None)

    result = asyncio.run(tool.execute(document="sample.txt"))

    assert "requires a supported sandbox" in result.message
    assert events == []
    assert "helpers.sandbox" not in sys.modules

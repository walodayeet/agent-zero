"""Tab-persistence guards re-pointed from v2.16 to v3's shared browser runtime.

v3 removed per-context tab scoping (`browser_tab_scope`), per-page `context_id`
storage, `_restore_tabs_for_scope`, `_save_browser_tabs` and `list_runtime_sessions`.
The behaviour that survives lives in `plugins/_browser/sandbox/runtime.py`:

* `saved_tabs` / `on_tabs` one-shot legacy import (constructor + `_start`),
* `_on_context_closed` discarding live state without persisting an empty list,
* popup-to-opener matching via `_pending_popups` keyed by the opener page,
* one shared runtime whose tabs are visible to every chat, with `context_id`
  reported from the *requesting* context,
* `browser_viewer_sessions` always listing all shared-runtime tabs.
"""

import asyncio
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import kvp
from plugins._browser.sandbox.runtime import BrowserPage, _BrowserRuntimeCore
import plugins._browser.helpers.runtime as browser_runtime_module
import plugins._browser.sandbox.runtime as browser_sandbox_runtime_module
import plugins._browser.api.ws_browser as ws_browser_module


class _FakePage:
    """Minimal CDPPage stand-in: url, liveness, event hooks, evaluate, goto."""

    def __init__(self, url="about:blank", opener=None):
        self.url = url
        self._closed = False
        self._opener = opener
        self.events = []

    def is_closed(self):
        return self._closed

    def on(self, event, callback):
        self.events.append(event)

    async def opener(self):
        return self._opener

    async def close(self):
        self._closed = True

    async def goto(self, url, **kwargs):
        self.url = url

    async def evaluate(self, script, *args, **kwargs):
        return {"title": self.url, "visible": False, "focused": False}


class _FakeContext:
    def __init__(self):
        self.pages = []
        self.closed = False
        self.events = []

    def on(self, event, callback):
        self.events.append(event)

    async def new_page(self, **kwargs):
        page = _FakePage()
        self.pages.append(page)
        return page

    async def close(self):
        self.closed = True


def _core(context_id="shared", **kwargs):
    return _BrowserRuntimeCore(context_id, **kwargs)


def test_unexpected_browser_exit_keeps_last_saved_tabs(monkeypatch):
    """A crashed Chromium must not persist an empty tab list or reopen on poll."""
    saved = []
    writes = []
    monkeypatch.setattr(kvp, "set_persistent", lambda *a, **k: writes.append(a))

    core = _core(on_tabs=lambda tabs: saved.append(tabs))
    core.context = SimpleNamespace(closed=False)
    core.pages = {1: BrowserPage(1, _FakePage("https://example.com/"))}

    core._on_context_closed()

    assert saved == []
    assert writes == []
    assert core.pages == {}
    assert core.context is None
    # Empty `saved_tabs` (not None) makes `_has_restorable_tabs()` false, so the
    # next viewer poll cannot resurrect the window the user just closed.
    assert core.saved_tabs == []
    assert core._has_restorable_tabs() is False


@pytest.mark.anyio
async def test_legacy_saved_tabs_are_imported_once_then_released(monkeypatch, tmp_path):
    """The one-shot v2.16 URL list is restored at start, then handed to Chromium."""
    tabs = [{"url": "https://example.com/one"}, {"url": "https://example.org/two"}]
    launched = {}
    observed = []

    class _FakeCDPContext:
        @classmethod
        async def launch(cls, executable, args, **kwargs):
            launched["args"] = list(args)
            context = _FakeContext()
            bootstrap = _FakePage("about:blank")
            context.pages = [bootstrap]
            launched["context"] = context
            launched["bootstrap"] = bootstrap
            return context

    monkeypatch.setattr(browser_sandbox_runtime_module, "CDPContext", _FakeCDPContext)

    core = _core(
        config={"xvfb_display": False},
        launch_config={"args": [], "proxy": None},
        profile=str(tmp_path / "profile"),
        downloads=str(tmp_path / "downloads"),
        tabs=list(tabs),
        on_tabs=lambda value: observed.append(value),
    )

    async def fake_goto(page, url, **kwargs):
        page.url = url

    monkeypatch.setattr(core, "_goto", fake_goto)

    await core._start()

    assert core.saved_tabs is None
    assert observed == [None]
    assert [core.pages[bid].page.url for bid in sorted(core.pages)] == [
        "https://example.com/one",
        "https://example.org/two",
    ]
    # Legacy list import happens exactly once; the bootstrap page is consumed.
    assert core._bootstrap_page is None
    assert "--restore-last-session" not in launched["args"]


@pytest.mark.anyio
async def test_shared_browser_runtime_reports_requesting_context_for_all_tabs():
    """v3 shares tabs across chats: every request sees all tabs, labelled per request."""
    page_a = _FakePage("https://example.com/")
    page_b = _FakePage("https://example.org/")
    core = _core()
    core.context = SimpleNamespace(closed=False)
    core.pages = {1: BrowserPage(1, page_a), 2: BrowserPage(2, page_b)}

    token = core.request_context_id.set("ctx-a")
    try:
        listing = await core.list()
        assert [browser["id"] for browser in listing["browsers"]] == [1, 2]
        assert {browser["context_id"] for browser in listing["browsers"]} == {"ctx-a"}
        with pytest.raises(KeyError, match="Browser 9 is not open"):
            await core._state(9)
    finally:
        core.request_context_id.reset(token)

    token = core.request_context_id.set("ctx-b")
    try:
        listing = await core.list()
        assert [browser["id"] for browser in listing["browsers"]] == [1, 2]
        assert {browser["context_id"] for browser in listing["browsers"]} == {"ctx-b"}
    finally:
        core.request_context_id.reset(token)


@pytest.mark.anyio
async def test_shared_browser_runtime_matches_popup_to_its_opener_page():
    """A popup resolves only the waiter registered for the page that opened it."""
    opener_a = _FakePage("https://example.com/")
    opener_b = _FakePage("https://example.org/")
    core = _core()
    core.pages = {1: BrowserPage(1, opener_a), 2: BrowserPage(2, opener_b)}

    loop = asyncio.get_running_loop()
    waiter_a = loop.create_future()
    waiter_b = loop.create_future()
    core._pending_popups = {waiter_a: opener_a, waiter_b: opener_b}

    popup = _FakePage("about:blank", opener=opener_b)
    await core._on_new_page_async(popup)

    assert waiter_b.done() and not waiter_b.cancelled()
    assert waiter_b.result() == next(
        bid for bid, entry in core.pages.items() if entry.page is popup
    )
    assert waiter_a.done() is False
    assert list(core._pending_popups) == [waiter_a, waiter_b]


@pytest.mark.anyio
async def test_shared_runtime_session_list_includes_tabs_from_other_chats(monkeypatch):
    """The session listing surfaces every shared-runtime tab, active chat or not."""

    class FakeRuntime:
        async def call(self, method, *args, **kwargs):
            assert method == "list"
            return {
                "browsers": [
                    {"id": 1, "context_id": "ctx-a", "currentUrl": "https://example.com/"},
                    {"id": 2, "context_id": "ctx-b", "currentUrl": "https://example.org/"},
                ],
                "last_interacted_browser_id": 2,
            }

    async def fake_get_runtime(context_id, create=True):
        assert context_id == "ctx-b"
        assert create is False
        return FakeRuntime()

    monkeypatch.setattr(ws_browser_module, "get_runtime", fake_get_runtime)

    handler = ws_browser_module.WsBrowser(SimpleNamespace(), threading.RLock(), manager=None)
    result = await handler.process("browser_viewer_sessions", {"context_id": "ctx-b"}, "sid-1")

    assert [browser["id"] for browser in result["browsers"]] == [1, 2]
    assert result["all_browsers"] is True
    assert result["tab_scope"] == "shared"
    assert result["context_id"] == "ctx-b"

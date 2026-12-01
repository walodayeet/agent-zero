"""Dependency-light fakes and helpers for testing plugins.

Plugin tests should not boot an agent. ``fake_agent()`` and ``fake_loop_data()``
cover the attributes extensions actually touch, and ``run_hook()`` loads a
plugin's extension classes for one point and runs them against those fakes.

Example::

    from helpers import plugin_testing

    results = plugin_testing.run_hook("my_plugin", "monologue_end")
    assert results and results[0]["ok"]

Everything here is synchronous and catches per-extension errors into the return
value, so a broken plugin cannot take down the test session.
"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any


class _FakeLog:
    """Records ``log(**kwargs)`` calls made by extensions."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def log(self, **kwargs: Any) -> dict[str, Any]:
        self.records.append(kwargs)
        return kwargs

    __call__ = log


class _FakeContext:
    def __init__(self, context_id: str = "conformance-test") -> None:
        self.id = context_id
        self.log = _FakeLog()
        self.data: dict[str, Any] = {}

    def get_data(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set_data(self, key: str, value: Any) -> None:
        self.data[key] = value


class _FakeConfig:
    def __init__(self) -> None:
        self.profile = ""
        self.project = ""


class FakeHistory:
    """Minimal history stub: just enough for extensions that inspect or append."""

    def __init__(self) -> None:
        self.messages: list[Any] = []

    def add(self, message: Any) -> None:
        self.messages.append(message)

    def output(self) -> str:
        return ""

    def __len__(self) -> int:
        return len(self.messages)


class FakeAgent:
    """Stand-in for ``agent.Agent`` used by extension unit tests."""

    agent_name = "conformance-test"

    def __init__(self) -> None:
        self.context = _FakeContext()
        self.config = _FakeConfig()
        self.history = FakeHistory()
        self.data: dict[str, Any] = {}

    def get_data(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set_data(self, key: str, value: Any) -> None:
        self.data[key] = value

    def read_prompt(self, name: str, **kwargs: Any) -> str:
        return ""

    def parse_prompt(self, name: str, **kwargs: Any) -> str:
        return ""


class _FakeHistoryOutput:
    def output_langchain(self, *args: Any, **kwargs: Any) -> str:
        return ""


class _FakeUserMessage:
    def __init__(self) -> None:
        self.message = ""
        self.attachments: list[Any] = []


class FakeLoopData:
    """Stand-in for ``agent.Agent.LoopData``."""

    def __init__(self) -> None:
        self.iteration = 0
        self.system = ""
        self.extras_temporary: dict[str, Any] = {}
        self.extras_persistent: dict[str, Any] = {}
        self.protocol_temporary: list[Any] = []
        self.protocol_persistent: list[Any] = []
        self.params_temporary: dict[str, Any] = {}
        self.params_persistent: dict[str, Any] = {}
        self.history_output = _FakeHistoryOutput()
        self.user_message = _FakeUserMessage()


def fake_agent() -> FakeAgent:
    """Return a fresh agent stand-in for extension tests."""
    return FakeAgent()


def fake_loop_data() -> FakeLoopData:
    """Return a fresh loop-data stand-in for extension tests."""
    return FakeLoopData()


def _clear_extension_caches() -> None:
    from helpers import cache

    cache.clear("*(plugins)*")
    cache.clear("*(extensions)*")


def _class_source(cls: type) -> Path | None:
    """Source file for a class loaded by name (modules are not in ``sys.modules``)."""
    execute = getattr(cls, "execute", None)
    code = getattr(execute, "__code__", None)
    if code is not None:
        return Path(code.co_filename)
    try:
        return Path(inspect.getfile(cls))
    except (TypeError, OSError):
        return None


def _run_result(value: Any) -> Any:
    if not inspect.isawaitable(value):
        return value
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(value)
    # Already inside an event loop: run the coroutine on its own thread.
    import threading

    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box["value"] = asyncio.run(value)
        except BaseException as exc:  # pragma: no cover - surfaced below
            box["error"] = exc

    thread = threading.Thread(target=runner)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def run_hook(plugin: str, point: str, **kwargs: Any) -> list[dict[str, Any]]:
    """Execute *plugin*'s extension classes for *point*.

    Extensions are discovered through ``helpers.extension._get_extension_classes``
    (so normal ordering/override semantics apply) and filtered to files inside
    the plugin directory. Each result is ``{"class", "ok", "result"|"error"}``;
    a failing extension never aborts the rest.
    """
    from helpers import extension, plugins

    plugin_dir = plugins.find_plugin_dir(plugin)
    if not plugin_dir:
        raise FileNotFoundError(f"plugin not found: {plugin}")
    root = Path(plugin_dir).resolve()

    _clear_extension_caches()
    agent = fake_agent()
    classes = extension._get_extension_classes(point, agent=agent, **kwargs)

    results: list[dict[str, Any]] = []
    for cls in classes:
        source = _class_source(cls)
        if source is None:
            continue
        try:
            source = source.resolve()
        except OSError:
            continue
        if not source.is_relative_to(root):
            continue
        entry: dict[str, Any] = {"class": cls.__name__, "ok": True}
        try:
            instance = cls(agent=agent)
            entry["result"] = _run_result(instance.execute(**kwargs))
        except Exception as exc:
            entry["ok"] = False
            entry["error"] = f"{type(exc).__name__}: {exc}"
        results.append(entry)
    return results

"""Standalone worker that executes plugin extensions in a child process.

Launched by :mod:`helpers.plugin_subprocess` as::

    python -m helpers.plugin_worker --plugin NAME --root PATH

Protocol: newline-delimited JSON on stdin/stdout, one response per request.
Nothing but protocol lines may reach stdout, so the process keeps a private
handle to stdout and redirects ``sys.stdout`` to stderr for everything else
(plugin imports and extension code included).

Requests::

    {"id": 1, "op": "ping"}
    {"id": 2, "op": "execute", "point": "monologue_end", "kwargs": {...}}
    {"id": 3, "op": "shutdown"}

Responses::

    {"id": 1, "ok": true, "plugin": "demo"}
    {"id": 2, "ok": true, "results": [...]}
    {"id": 2, "ok": false, "error": "ValueError: boom"}
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import inspect
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

MODULE_NAMESPACE = "a0_subprocess_plugin"
UNSERIALIZABLE = "<unserializable>"

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def json_safe(value: Any) -> Any:
    """Convert *value* into something ``json.dumps`` accepts.

    Unsupported objects (callables, instances, bytes...) become
    ``"<unserializable>"`` instead of raising: a plugin result must never take
    down the worker.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [json_safe(item) for item in value]
    return UNSERIALIZABLE


def _identifier(part: str) -> str:
    cleaned = re.sub(r"\W", "_", str(part), flags=re.ASCII)
    return cleaned or "_"


def _ensure_package(name: str, path: Path | None = None) -> ModuleType:
    module = sys.modules.get(name)
    if module is None:
        module = ModuleType(name)
        module.__path__ = []  # type: ignore[attr-defined]
        sys.modules[name] = module
    if path is not None:
        entry = str(path)
        if entry not in module.__path__:  # type: ignore[attr-defined]
            module.__path__.append(entry)  # type: ignore[attr-defined]
    return module


def _load_module(path: Path, plugin: str, point: str, folder: Path) -> ModuleType:
    """Import one extension file under the synthetic plugin namespace."""
    name = ".".join(
        (
            MODULE_NAMESPACE,
            _identifier(plugin),
            _identifier(point),
            _identifier(path.stem),
        )
    )
    existing = sys.modules.get(name)
    if existing is not None:
        return existing

    _ensure_package(MODULE_NAMESPACE)
    _ensure_package(f"{MODULE_NAMESPACE}.{_identifier(plugin)}", folder.parents[2])
    _ensure_package(f"{MODULE_NAMESPACE}.{_identifier(plugin)}.{_identifier(point)}", folder)

    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load extension module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def load_classes(plugin_root: Path, plugin: str, point: str) -> list[type]:
    """Classes defined by ``<root>/extensions/python/<point>/*.py``, sorted by file."""
    folder = plugin_root / "extensions" / "python" / point
    if not folder.is_dir():
        return []
    classes: list[type] = []
    for path in sorted(folder.glob("*.py")):
        if path.name.startswith("__"):
            continue
        module = _load_module(path, plugin, point, folder)
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ != module.__name__:
                continue
            if getattr(cls, "execute", None) is None:
                continue
            classes.append(cls)
    return classes


def _instantiate(cls: type) -> Any:
    """Build the extension the way the framework does, ``agent=None`` included."""
    try:
        parameters = inspect.signature(cls).parameters
    except (TypeError, ValueError):
        return cls()
    if "agent" in parameters or any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
    ):
        return cls(agent=None)
    return cls()


async def _run(classes: list[type], kwargs: dict[str, Any]) -> list[Any]:
    results: list[Any] = []
    for cls in classes:
        instance = _instantiate(cls)
        value = instance.execute(**kwargs)
        if inspect.isawaitable(value):
            value = await value
        results.append(json_safe(value))
    return results


def execute_point(
    plugin: str, plugin_root: Path, point: str, kwargs: dict[str, Any] | None
) -> list[Any]:
    classes = load_classes(plugin_root, plugin, point)
    safe_kwargs = {
        str(key): json_safe(value) for key, value in (kwargs or {}).items()
    }
    if not classes:
        return []
    return asyncio.run(_run(classes, safe_kwargs))


def handle_request(
    request: dict[str, Any], plugin: str, plugin_root: Path
) -> tuple[dict[str, Any], bool]:
    """Return ``(response, should_shutdown)`` for one decoded request."""
    request_id = request.get("id")
    op = str(request.get("op") or "execute")
    if op == "ping":
        return {"id": request_id, "ok": True, "plugin": plugin}, False
    if op == "shutdown":
        return {"id": request_id, "ok": True, "plugin": plugin}, True
    if op != "execute":
        return {"id": request_id, "ok": False, "error": f"unknown op: {op}"}, False

    point = str(request.get("point") or "")
    if not point:
        return {"id": request_id, "ok": False, "error": "missing point"}, False
    try:
        results = execute_point(plugin, plugin_root, point, request.get("kwargs"))
    except Exception as exc:  # SystemExit/KeyboardInterrupt must kill the worker
        return {
            "id": request_id,
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }, False
    return {"id": request_id, "ok": True, "results": results}, False


def _write(stream, payload: dict[str, Any]) -> None:
    stream.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    stream.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin", required=True)
    parser.add_argument("--root", required=True)
    args = parser.parse_args(argv)

    protocol_out = sys.stdout
    sys.stdout = sys.stderr  # only protocol lines may use the real stdout

    plugin_root = Path(args.root).expanduser().resolve()
    if not plugin_root.is_dir():
        print(f"plugin_worker: no plugin directory at {plugin_root}", file=sys.stderr)
        return 2

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError as exc:
            _write(protocol_out, {"id": None, "ok": False, "error": f"bad request: {exc}"})
            continue
        if not isinstance(request, dict):
            _write(protocol_out, {"id": None, "ok": False, "error": "request must be an object"})
            continue
        try:
            response, shutdown = handle_request(request, args.plugin, plugin_root)
        except BaseException as exc:  # never leave a request unanswered
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            response, shutdown = (
                {"id": request.get("id"), "ok": False, "error": f"{type(exc).__name__}: {exc}"},
                False,
            )
        _write(protocol_out, response)
        if shutdown:
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

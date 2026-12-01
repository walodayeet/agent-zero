"""Static conformance checks for Agent Zero plugins.

``run(plugin)`` inspects a plugin directory and reports pass/warn/fail rows for
the things that most often break a plugin at load time: the manifest, declared
capabilities, lifecycle hooks, tool prompts, extension points, WebUI seams and
packaging hygiene. It never imports plugin code unless ``A0_CONFORMANCE_BUDGET_MS``
is set, so it is safe to call against untrusted trees.

Layout expectations come from ``helpers.plugin_scaffold`` and
``docs/guides/create-plugin.md``::

    <plugin>/plugin.yaml
    <plugin>/hooks.py                  # install / uninstall
    <plugin>/tools/<tool>.py           # + prompts/agent.system.tool.<tool>.md
    <plugin>/extensions/python/<point>/<file>.py
    <plugin>/extensions/webui/<seam>/<file>.js
"""

from __future__ import annotations

import os
import py_compile
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from helpers import plugin_capabilities
from helpers import plugins as plugin_helpers
from helpers import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
PY_EXTENSIONS_DIR = REPO_ROOT / "extensions" / "python"
WEBUI_EXTENSIONS_DIR = REPO_ROOT / "extensions" / "webui"
WEBUI_SEAMS_DOC = REPO_ROOT / "docs" / "guides" / "webui-plugin-seams.md"

MAX_ASSET_BYTES = 5 * 1024 * 1024
FORBIDDEN_DIRS = {"__pycache__"}
FORBIDDEN_SUFFIXES = {".pem", ".key"}
_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*$")


def run(plugin: str) -> dict[str, Any]:
    """Run all conformance checks for *plugin* and return a report dict."""
    plugin_dir = plugin_helpers.find_plugin_dir(plugin)
    if not plugin_dir:
        raise FileNotFoundError(f"plugin not found: {plugin}")
    root = Path(plugin_dir)

    checks = [
        _check_manifest(plugin, root),
        _check_capabilities(root),
        _check_lifecycle(root),
        _check_tools(root),
        _check_hooks(root),
        _check_webui(root),
        _check_hygiene(root),
    ]

    budget = (os.environ.get("A0_CONFORMANCE_BUDGET_MS") or "").strip()
    if budget:
        checks.append(_check_budget(root, budget))

    return {
        "plugin": plugin,
        "ok": all(check["status"] != "fail" for check in checks),
        "checks": checks,
    }


def _row(check_id: str, status: str, detail: str) -> dict[str, str]:
    return {"id": check_id, "status": status, "detail": detail}


def _manifest_data(root: Path) -> dict[str, Any] | None:
    try:
        data = yaml.loads((root / "plugin.yaml").read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _check_manifest(plugin: str, root: Path) -> dict[str, str]:
    path = root / "plugin.yaml"
    if not path.is_file():
        return _row("manifest", "fail", "plugin.yaml is missing")
    try:
        data = yaml.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return _row("manifest", "fail", f"plugin.yaml does not parse: {exc}")
    if not isinstance(data, dict):
        return _row("manifest", "fail", "plugin.yaml must be a mapping")

    problems: list[str] = []
    warnings: list[str] = []
    name = data.get("name")
    if not name:
        problems.append("name is missing")
    elif str(name) != plugin:
        problems.append(f"name '{name}' does not match directory '{plugin}'")
    version = data.get("version")
    if version is None or str(version).strip() == "":
        warnings.append("version is missing")

    if problems:
        return _row("manifest", "fail", "; ".join(problems + warnings))
    if warnings:
        return _row("manifest", "warn", "; ".join(warnings))
    return _row("manifest", "pass", f"{plugin} v{version}")


def _check_capabilities(root: Path) -> dict[str, str]:
    data = _manifest_data(root)
    if data is None or "capabilities" not in data:
        return _row("capabilities", "warn", "legacy manifest: no capabilities key")
    declared = data.get("capabilities")
    if not isinstance(declared, list):
        return _row("capabilities", "fail", "capabilities must be a list")

    names = [str(item).strip() for item in declared if str(item).strip()]
    unknown = sorted({item for item in names if item not in plugin_capabilities.CAPABILITIES})
    if unknown:
        return _row("capabilities", "fail", f"unknown capabilities: {', '.join(unknown)}")
    if not names:
        return _row("capabilities", "pass", "no capabilities declared")
    return _row("capabilities", "pass", f"{len(names)} declared: {', '.join(names)}")


def _defined_functions(path: Path) -> set[str]:
    """Top-level function names defined in *path* (AST only, no import)."""
    import ast

    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, UnicodeDecodeError):
        return set()
    return {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _check_lifecycle(root: Path) -> dict[str, str]:
    problems: list[str] = []
    warnings: list[str] = []
    hooks = root / "hooks.py"
    if not hooks.is_file():
        # Plenty of stateless plugins never need setup; the lifecycle contract is
        # mandatory only when the plugin installs or owns resources.
        warnings.append("hooks.py is missing (fine for stateless plugins)")
    else:
        defined = _defined_functions(hooks)
        missing = [name for name in ("install", "uninstall") if name not in defined]
        if missing:
            warnings.append(f"hooks.py does not define: {', '.join(missing)}")
    if (root / "execute.py").is_file():
        warnings.append("execute.py present: manual setup ops are discouraged")

    if problems:
        return _row("lifecycle", "fail", "; ".join(problems + warnings))
    if warnings:
        return _row("lifecycle", "warn", "; ".join(warnings))
    return _row("lifecycle", "pass", "install/uninstall hooks present")


def _check_tools(root: Path) -> dict[str, str]:
    tools_dir = root / "tools"
    tool_files = (
        sorted(
            tool
            for tool in tools_dir.glob("*.py")
            if tool.stem != "__init__" and not tool.name.startswith("_")
        )
        if tools_dir.is_dir()
        else []
    )
    if not tool_files:
        return _row("tools", "pass", "no tools")

    problems: list[str] = []
    warnings: list[str] = []
    prompts_dir = root / "prompts"
    shared_prompts = sorted(prompts_dir.glob("agent.system.tool.*.md")) if prompts_dir.is_dir() else []
    with tempfile.TemporaryDirectory() as tmp:
        for tool in tool_files:
            prompt = prompts_dir / f"agent.system.tool.{tool.stem}.md"
            if not prompt.is_file():
                # Bundled families share one prompt for several tools (memory has
                # five tools and one agent.system.tool.memory.md); only a plugin
                # with no tool prompt at all is a hard failure.
                if not shared_prompts:
                    problems.append(f"{tool.name}: no agent.system.tool.*.md prompt in the plugin")
                else:
                    warnings.append(f"{tool.name}: no dedicated prompt")
            try:
                py_compile.compile(
                    str(tool),
                    cfile=os.path.join(tmp, f"{tool.stem}.{abs(hash(str(tool)))}.pyc"),
                    doraise=True,
                )
            except py_compile.PyCompileError as exc:
                problems.append(f"{tool.name}: {exc.msg.strip()}")

    if problems:
        return _row("tools", "fail", "; ".join(problems + warnings))
    if warnings:
        return _row("tools", "warn", "; ".join(warnings))
    return _row("tools", "pass", f"{len(tool_files)} tool(s) with prompts")


_EXTENSION_CALL_RE = re.compile(
    r"""call_extensions(?:_sync|_async)?\(\s*["']([A-Za-z0-9_]+)["']"""
)
# Deferred dispatch: `DeferredTask().start_task(call_extensions_async, "point")`.
_DEFERRED_DISPATCH_RE = re.compile(
    r"""start_task\(\s*call_extensions_(?:sync|async)\s*,\s*["']([A-Za-z0-9_]+)["']"""
)
_SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", "tests"}


def _dispatched_points() -> set[str]:
    """Extension points invoked from code, even when no default folder exists."""
    points: set[str] = set()
    for directory, dirnames, filenames in os.walk(REPO_ROOT):
        dirnames[:] = [name for name in dirnames if name not in _SKIP_DIRS]
        relative = Path(directory).relative_to(REPO_ROOT)
        if relative.parts == ("usr",):
            # User plugins dispatch custom points (e.g. embedding_model_changed);
            # chats/state/metrics are data, not code.
            dirnames[:] = [name for name in dirnames if name == "plugins"]
        for filename in filenames:
            if not filename.endswith(".py"):
                continue
            try:
                text = (Path(directory) / filename).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            points.update(_EXTENSION_CALL_RE.findall(text))
            points.update(_DEFERRED_DISPATCH_RE.findall(text))
    return points


def _known_python_points() -> set[str]:
    points = _dispatched_points()
    if PY_EXTENSIONS_DIR.is_dir():
        points.update(path.name for path in PY_EXTENSIONS_DIR.iterdir() if path.is_dir())
    return points


def _check_hooks(root: Path) -> dict[str, str]:
    ext_dir = root / "extensions" / "python"
    if not ext_dir.is_dir():
        return _row("hooks", "pass", "no python extensions")
    known = _known_python_points()
    declared = sorted({path.name for path in ext_dir.iterdir() if path.is_dir()})
    unknown = [name for name in declared if name not in known]
    if unknown:
        # Dynamic dispatch (`f"{provider}_changed"`) is not visible to the static
        # scan, so an unknown point is a warning, not a hard failure.
        return _row(
            "hooks",
            "warn",
            f"unknown extension points: {', '.join(unknown)}; "
            f"known: {', '.join(name for name in declared if name in known) or 'none'}",
        )
    return _row("hooks", "pass", f"{len(declared)} extension point(s): {', '.join(declared)}")


def _known_webui_seams() -> set[str]:
    seams: set[str] = set()
    if WEBUI_EXTENSIONS_DIR.is_dir():
        seams.update(path.name for path in WEBUI_EXTENSIONS_DIR.iterdir() if path.is_dir())
    try:
        text = WEBUI_SEAMS_DOC.read_text(encoding="utf-8")
    except OSError:
        return seams
    for block in re.findall(r"`([^`]+)`", text):
        for token in re.split(r"[\s|]+", block):
            token = token.strip().strip(",")
            if len(token) >= 3 and _IDENTIFIER_RE.match(token) and not token.endswith(".js"):
                seams.add(token)
    # Table rows list paired slots (`main-start|end`) outside backticks too.
    for line in text.splitlines():
        for token in re.split(r"[\s|`]+", line):
            token = token.strip().strip(".,;:")
            if token.count("-") >= 2 and len(token) >= 8 and _IDENTIFIER_RE.match(token):
                if not token.endswith(("-start", "-end")) and not token.endswith(".js"):
                    continue
                seams.add(token)
    # HTML slots are the authoritative list: `<x-extension id="...">`.
    for html in REPO_ROOT.glob("webui/**/*.html"):
        try:
            text = html.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        seams.update(re.findall(r'x-extension\s+id="([a-z0-9_-]+)"', text))
    return seams


def _check_webui(root: Path) -> dict[str, str]:
    ext_dir = root / "extensions" / "webui"
    if not ext_dir.is_dir():
        return _row("webui", "pass", "no webui extensions")
    known = _known_webui_seams()
    declared = sorted({path.name for path in ext_dir.iterdir() if path.is_dir()})
    unknown = [name for name in declared if name not in known]
    if unknown:
        return _row("webui", "warn", f"unknown webui seams: {', '.join(unknown)}")
    return _row("webui", "pass", f"{len(declared)} seam(s): {', '.join(declared)}")


def _check_hygiene(root: Path) -> dict[str, str]:
    problems: list[str] = []
    warnings: list[str] = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [name for name in dirnames if name not in {".git", ".venv", "node_modules"}]
        for name in list(dirnames):
            if name in FORBIDDEN_DIRS:
                # Runtime bytecode caches are normal for an installed plugin; they
                # only matter for a submission tree.
                warnings.append(
                    f"artifact directory: {(Path(directory) / name).relative_to(root)}"
                )
                dirnames.remove(name)
        for filename in filenames:
            path = Path(directory) / filename
            if filename == ".env" or path.suffix.lower() in FORBIDDEN_SUFFIXES:
                problems.append(f"forbidden file: {path.relative_to(root)}")
            try:
                size = path.stat().st_size
            except OSError:
                continue
            relative = str(path.relative_to(root)).replace(os.sep, "/")
            runtime_data = relative.startswith(("data/", "cache/", "models/", "tmp/"))
            if size > MAX_ASSET_BYTES and not runtime_data:
                warnings.append(
                    f"large file {relative} ({size // (1024 * 1024)} MB)"
                )
    if not (root / "README.md").is_file():
        warnings.append("README.md is missing")

    if problems:
        return _row("hygiene", "fail", "; ".join(problems + warnings))
    if warnings:
        return _row("hygiene", "warn", "; ".join(warnings))
    return _row("hygiene", "pass", "clean")


def _check_budget(root: Path, raw_budget: str) -> dict[str, str]:
    try:
        budget_ms = float(raw_budget)
    except ValueError:
        return _row("budget", "warn", f"A0_CONFORMANCE_BUDGET_MS is not a number: {raw_budget}")

    ext_dir = root / "extensions" / "python"
    if not ext_dir.is_dir():
        return _row("budget", "pass", "no python extensions to time")

    try:
        from helpers import extension, modules
    except Exception as exc:  # pragma: no cover - import guard only
        return _row("budget", "warn", f"cannot import extension loader: {exc}")

    slow: list[str] = []
    errors: list[str] = []
    for point_dir in sorted(path for path in ext_dir.iterdir() if path.is_dir()):
        try:
            classes = modules.load_classes_from_folder(
                str(point_dir), "*", extension.Extension
            )
        except Exception as exc:
            errors.append(f"{point_dir.name}: import failed: {exc}")
            continue
        for cls in classes:
            started = time.perf_counter()
            try:
                cls(agent=None)
            except Exception as exc:
                errors.append(f"{cls.__name__}: construct failed: {exc}")
                continue
            elapsed_ms = (time.perf_counter() - started) * 1000
            if elapsed_ms > budget_ms:
                slow.append(f"{cls.__name__} {elapsed_ms:.1f}ms")

    details = slow + errors
    if details:
        return _row("budget", "warn", f"budget {budget_ms:.0f}ms: " + "; ".join(details))
    return _row("budget", "pass", f"within {budget_ms:.0f}ms")

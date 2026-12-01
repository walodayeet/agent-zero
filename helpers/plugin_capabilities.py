"""Plugin authority gate: manifest-declared capabilities, grants, audit.

An in-process plugin can always ``import os`` / ``requests`` directly, so this is
**consent plus audit, never containment**. It answers one question at the places
where Agent Zero owns the side effect: may this plugin do this?

Three modes via ``A0_PLUGIN_GATE``:

* ``shadow`` (default) — decide and audit, never block. Use it to learn what the
  installed plugins actually need before enforcing anything.
* ``enforce`` — deny with :class:`PluginCapabilityDenied` (a repairable error,
  so a tool failure becomes a readable result instead of a traceback).
* ``off`` — do nothing.

Attribution walks the call stack for a file under ``usr/plugins/<name>/`` (user
plugins are gated; bundled ``plugins/`` ship with the framework and stay trusted).
Grants live in ``usr/state/plugin_grants.json``; the audit trail is appended to
``usr/state/plugin_audit.jsonl`` (rotated by :mod:`helpers.housekeeping` tools).

A manifest that predates the gate (no ``capabilities:`` key at all) is treated as
legacy and allowed, so installing the gate never breaks an existing plugin. New
manifests must declare capabilities, and declaring one without a matching grant
is a denial in ``enforce`` mode.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

from helpers.errors import RepairableException

CAPABILITIES: dict[str, str] = {
    "tools.override": "Replace or shadow a bundled tool implementation.",
    "llm.call": "Make LLM calls through the framework transport.",
    "llm.provider_override": "Use an LLM provider other than the active preset.",
    "llm.model_override": "Use an LLM model other than the active preset.",
    "secrets.read": "Read the secrets store.",
    "secrets.write": "Modify the secrets store.",
    "fs.write.workdir": "Write files inside the agent workdir / install tree.",
    "fs.write.any": "Write files anywhere on the host filesystem.",
    "subprocess": "Install, update or remove plugins and run lifecycle hooks.",
    "webui.inject": "Inject WebUI extensions.",
    "history.mutate": "Rewrite conversation history / prompt sections.",
    "events.publish": "Publish events on the plugin event bus.",
}

GRANTS_FILE = "state/plugin_grants.json"
AUDIT_FILE = "state/plugin_audit.jsonl"
AUDIT_MAX_BYTES = 4 * 1024 * 1024
AUDIT_DEDUPE_SECONDS = 60.0

_PLUGIN_SCOPE: ContextVar[str | None] = ContextVar("a0_plugin_scope", default=None)
_MANIFEST_CACHE: dict[str, tuple[float, set[str] | None]] = {}
_LOCK = threading.RLock()
_SEEN: dict[tuple[str, str, str], float] = {}
_REENTRY = threading.local()


class PluginCapabilityDenied(RepairableException):
    """Raised in enforce mode when a plugin lacks a declared + granted capability.

    Subclasses :class:`helpers.errors.RepairableException`, so a tool call that is
    denied becomes a readable ``Error: …`` result for the model instead of an
    unhandled traceback that ends the turn.
    """


def mode() -> str:
    value = (os.environ.get("A0_PLUGIN_GATE") or "shadow").strip().lower()
    return value if value in {"off", "shadow", "enforce"} else "shadow"


def trusted(plugin: str | None) -> bool:
    """Bundled plugins (``plugins/``) ship with the framework and stay ungated."""
    return not plugin


@contextmanager
def plugin_scope(plugin: str | None) -> Iterator[None]:
    token = _PLUGIN_SCOPE.set(plugin or None)
    try:
        yield
    finally:
        _PLUGIN_SCOPE.reset(token)


def _strip(path: str) -> str:
    return path.replace("\\", "/")


def plugin_of_path(path: str) -> str | None:
    """Return the user-plugin name owning *path*, if any."""
    text = _strip(path or "")
    marker = "/usr/plugins/"
    index = text.find(marker)
    if index == -1:
        return None
    remainder = text[index + len(marker):]
    name = remainder.split("/", 1)[0]
    return name or None


def plugin_of_module(module: str) -> str | None:
    """Map ``usr.plugins.<name>...`` / ``plugins.<name>...`` module names."""
    parts = (module or "").split(".")
    if len(parts) >= 2 and parts[0] == "usr" and parts[1] == "plugins" and len(parts) >= 3:
        return parts[2]
    if len(parts) >= 2 and parts[0] == "plugins":
        return None  # bundled plugins are trusted
    return None


def caller_plugin(*, max_depth: int = 64) -> str | None:
    """Attribute the current call to a user plugin by walking frames."""
    scoped = _PLUGIN_SCOPE.get()
    if scoped:
        return scoped
    frame = sys._getframe(1)
    for _ in range(max_depth):
        if frame is None:
            break
        name = plugin_of_path(frame.f_code.co_filename)
        if name:
            return name
        frame = frame.f_back
    return None


def _state_path(relative: str) -> str:
    from helpers import files

    path = files.get_abs_path("usr", relative)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _read_grants() -> dict[str, Any]:
    try:
        path = _state_path(GRANTS_FILE)
        if not os.path.exists(path):
            return {}
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_grants(data: dict[str, Any]) -> None:
    path = _state_path(GRANTS_FILE)
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


def grants(plugin: str) -> dict[str, Any]:
    entry = _read_grants().get(plugin)
    return entry if isinstance(entry, dict) else {}


def grant(plugin: str, capability: str, *, source: str = "user-consent") -> None:
    if capability not in CAPABILITIES:
        raise ValueError(f"Unknown plugin capability: {capability}")
    with _LOCK:
        data = _read_grants()
        entry = data.setdefault(plugin, {})
        entry[capability] = {
            "granted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": source,
        }
        _write_grants(data)


def revoke(plugin: str, capability: str) -> None:
    with _LOCK:
        data = _read_grants()
        entry = data.get(plugin)
        if isinstance(entry, dict):
            entry.pop(capability, None)
            _write_grants(data)


def manifest_capabilities(plugin: str) -> set[str] | None:
    """Capabilities declared by the plugin manifest.

    ``None`` means the manifest predates the gate (legacy: allowed).
    """
    from helpers import plugins as plugins_helper
    from helpers import files

    plugin_dir = plugins_helper.find_plugin_dir(plugin)
    if not plugin_dir:
        return None
    manifest = files.get_abs_path(plugin_dir, "plugin.yaml")
    try:
        mtime = os.path.getmtime(manifest)
    except OSError:
        return None
    cached = _MANIFEST_CACHE.get(plugin)
    if cached and cached[0] == mtime:
        return cached[1]
    declared: set[str] | None = None
    try:
        data = files.read_file_yaml(manifest) or {}
        if isinstance(data, dict) and "capabilities" in data:
            raw = data.get("capabilities") or []
            if isinstance(raw, str):
                raw = [part.strip() for part in raw.split(",")]
            declared = {str(item).strip() for item in raw if str(item).strip()}
    except Exception:
        declared = None
    _MANIFEST_CACHE[plugin] = (mtime, declared)
    return declared


def check(plugin: str | None, capability: str) -> tuple[bool, str]:
    """Return ``(allowed, evidence)`` without side effects."""
    if trusted(plugin):
        return True, "framework"
    assert plugin is not None
    if capability not in CAPABILITIES:
        return False, "unknown-capability"
    declared = manifest_capabilities(plugin)
    if declared is None:
        return True, "legacy-manifest"
    if capability not in declared:
        return False, "not-declared"
    record = grants(plugin).get(capability)
    if isinstance(record, dict):
        return True, f"granted:{record.get('source') or 'unknown'}"
    return False, "not-granted"


def audit(
    plugin: str,
    capability: str,
    decision: str,
    evidence: str,
    target: str = "",
) -> None:
    key = (plugin, capability, decision)
    now = time.monotonic()
    with _LOCK:
        seen = _SEEN.get(key)
        if seen is not None and now - seen < AUDIT_DEDUPE_SECONDS:
            return
        _SEEN[key] = now
        try:
            path = _state_path(AUDIT_FILE)
            if os.path.exists(path) and os.path.getsize(path) > AUDIT_MAX_BYTES:
                os.replace(path, path + ".1")
            line = {
                "ts": round(time.time(), 3),
                "plugin": plugin,
                "capability": capability,
                "decision": decision,
                "evidence": evidence,
                "target": str(target)[:240],
            }
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, ensure_ascii=False) + "\n")
        except Exception:
            pass


def require(
    capability: str,
    target: Any = "",
    *,
    plugin: str | None = None,
    raise_on_deny: bool = True,
) -> bool:
    """Gate one side effect.

    Returns ``True`` when the caller may proceed. In ``shadow`` mode a denial is
    only audited; in ``enforce`` mode it raises :class:`PluginCapabilityDenied`.
    """
    if mode() == "off":
        return True
    if getattr(_REENTRY, "active", False):
        return True
    _REENTRY.active = True
    try:
        owner = plugin or caller_plugin()
    finally:
        _REENTRY.active = False
    if trusted(owner):
        return True
    assert owner is not None
    allowed, evidence = check(owner, capability)
    audit(owner, capability, "allow" if allowed else "deny", evidence, str(target))
    if allowed:
        return True
    if mode() == "enforce" and raise_on_deny:
        raise PluginCapabilityDenied(
            f"Plugin '{owner}' lacks capability '{capability}' (evidence: {evidence}). "
            f"Declare it in plugin.yaml capabilities and grant it for this plugin."
        )
    return False


def audit_tool_overrides(plugin: str, plugin_dir: str) -> list[str]:
    """Audit plugin tools that shadow a bundled core tool (never blocks loading).

    Loading happens during plugin discovery, so this only records the decision —
    raising here would make a plugin disappear from the list instead of failing one
    invocation with a recoverable error.
    """
    import glob as _glob

    from helpers import files

    collisions: list[str] = []
    core_dir = files.get_abs_path("tools")
    core = {os.path.splitext(os.path.basename(path))[0] for path in _glob.glob(os.path.join(core_dir, "*.py"))}
    if not core:
        return collisions
    for path in _glob.glob(os.path.join(plugin_dir, "tools", "*.py")):
        name = os.path.splitext(os.path.basename(path))[0]
        if name in {"__init__"} or name not in core:
            continue
        collisions.append(name)
        allowed, evidence = check(plugin, "tools.override")
        audit(plugin, "tools.override", "allow" if allowed else "deny", evidence, name)
    return collisions


INFERENCE_PATTERNS: dict[str, tuple[str, ...]] = {
    "llm.call": ("acompletion(", "litellm.completion", "from litellm", "import litellm"),
    "secrets.read": ("get_default_secrets_manager", "from helpers import secrets", "SecretsManager"),
    "secrets.write": ("save_secrets(", "save_secrets_with_merge("),
    "subprocess": ("import subprocess", "from subprocess", "subprocess.", "os.system("),
}
WRITE_FILE_TOKENS = (
    "write_file(",
    "write_file_bin(",
    "write_file_base64(",
    "move_file(",
    "create_dir(",
    "delete_file(",
    "shutil.copy",
    "write_text(",
    "write_bytes(",
)
WRITE_OPEN_RE = re.compile(r"open\([^)]*[\"'][wax]")


def infer_capabilities(plugin_dir: str) -> dict[str, Any]:
    """Static best-effort capability suggestion from plugin sources.

    Evidence, not authority: the audit log is the source of truth for what a
    plugin *does*. Used by the migration flow to seed manifests and grants.
    """
    import glob

    found: dict[str, list[str]] = {}
    files_scanned = 0
    for pattern in ("**/*.py", "**/*.js"):
        for path in glob.glob(os.path.join(plugin_dir, pattern), recursive=True):
            if any(part in path for part in ("__pycache__", "node_modules", "/tests/")):
                continue
            files_scanned += 1
            try:
                text = open(path, encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            rel = os.path.relpath(path, plugin_dir)
            if any(token in text for token in WRITE_FILE_TOKENS) or WRITE_OPEN_RE.search(text):
                found.setdefault("fs.write.any", []).append(rel)
            for capability, tokens in INFERENCE_PATTERNS.items():
                if any(token in text for token in tokens):
                    found.setdefault(capability, []).append(rel)
            if rel.startswith("extensions/webui/") or rel.startswith("webui/"):
                found.setdefault("webui.inject", []).append(rel)
    return {
        "plugin": os.path.basename(os.path.normpath(plugin_dir)),
        "files_scanned": files_scanned,
        "suggested": {cap: sorted(set(paths))[:5] for cap, paths in sorted(found.items()) if cap in CAPABILITIES},
        "note": "Static suggestion only; confirm with usr/state/plugin_audit.jsonl.",
    }


def capability_diff(plugin: str) -> dict[str, Any]:
    """Manifest vs grants, i.e. what an update/enable would require."""
    declared = manifest_capabilities(plugin) or set()
    granted = {cap for cap, record in grants(plugin).items() if isinstance(record, dict)}
    return {
        "plugin": plugin,
        "mode": mode(),
        "declared": sorted(declared),
        "granted": sorted(granted),
        "new": sorted(declared - granted),
        "removed": sorted(granted - declared),
        "legacy_manifest": manifest_capabilities(plugin) is None,
    }


def grant_status(plugin: str) -> dict[str, Any]:
    """Manifest + grant + decision snapshot, for UI/CLI surfaces."""
    declared = manifest_capabilities(plugin)
    records = grants(plugin)
    rows = []
    for capability in sorted(set(declared or []) | set(records)):
        allowed, evidence = check(plugin, capability)
        rows.append(
            {
                "capability": capability,
                "declared": declared is None or capability in declared,
                "granted": capability in records,
                "allowed": allowed,
                "evidence": evidence,
                "description": CAPABILITIES.get(capability, ""),
            }
        )
    return {"plugin": plugin, "mode": mode(), "legacy_manifest": declared is None, "capabilities": rows}

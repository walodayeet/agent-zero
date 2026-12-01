"""Plugin set lockfiles: export, diff and verify the installed plugin inventory.

A plugin set is a point-in-time snapshot of what a machine runs: name, manifest
metadata (version, capabilities, runtime, surfaces), the content digest from
:mod:`helpers.plugin_signature` and the toggle state. Writing it to
``usr/state/plugins.lock.json`` gives support (and CI) something to diff against
after an update, and :func:`verify_set` says which entries still carry a trusted
signature.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from helpers import files, plugin_signature, plugins

LOCK_FILE = ("usr", "state", "plugins.lock.json")
LOCK_VERSION = 1
CONFIG_FILE_NAME = "config.json"


def default_lock_path() -> str:
    return files.get_abs_path(*LOCK_FILE)


def _resolve_plugin_dir(name: str) -> str:
    """First plugin root (user before builtin) that actually holds a manifest."""
    for root in plugins.get_plugin_roots(name):
        if os.path.isfile(os.path.join(root, plugins.META_FILE_NAME)):
            return root
    return plugins.find_plugin_dir(name) or ""


def _manifest(plugin_dir: str) -> dict[str, Any]:
    data = files.read_file_yaml(os.path.join(plugin_dir, plugins.META_FILE_NAME))
    return data if isinstance(data, dict) else {}


def _manifest_fields(manifest: dict[str, Any]) -> dict[str, Any]:
    surfaces = manifest.get("surfaces") or []
    if isinstance(surfaces, str):
        surfaces = [surfaces]
    return {
        "version": str(manifest.get("version") or ""),
        "capabilities": sorted(str(item) for item in (manifest.get("capabilities") or [])),
        "runtime": manifest.get("runtime") or "",
        "surfaces": sorted(str(item) for item in surfaces),
    }


def _toggle_state(plugin_dir: str) -> str:
    """List-level enablement: explicit config.json flag, then toggle marker files."""
    config_path = os.path.join(plugin_dir, CONFIG_FILE_NAME)
    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as handle:
                config = json.load(handle)
        except (OSError, ValueError):
            config = None
        if isinstance(config, dict) and isinstance(config.get("enabled"), bool):
            return "enabled" if config["enabled"] else "disabled"

    if os.path.isfile(os.path.join(plugin_dir, plugins.DISABLED_FILE_NAME)):
        return "disabled"
    return "enabled"


def _entry(name: str) -> dict[str, Any]:
    plugin_dir = _resolve_plugin_dir(name)
    if not plugin_dir:
        raise FileNotFoundError(f"Plugin directory not found for '{name}'.")
    entry = _manifest_fields(_manifest(plugin_dir))
    entry["integrity"] = plugin_signature.compute_integrity(plugin_dir)
    entry["enabled"] = _toggle_state(plugin_dir)
    return entry


def _snapshot() -> dict[str, Any]:
    snapshot: dict[str, Any] = {
        "version": LOCK_VERSION,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "plugins": {},
    }
    errors: dict[str, str] = {}
    for name in plugins.get_plugins_list():
        try:
            snapshot["plugins"][name] = _entry(name)
        except Exception as exc:  # unreadable plugin must not break the export
            errors[name] = f"{type(exc).__name__}: {exc}"
    if errors:
        snapshot["errors"] = errors
    return snapshot


def export_set(path: str | None = None) -> dict:
    """Snapshot installed plugins and write the lockfile; returns the snapshot."""
    target = path or default_lock_path()
    snapshot = _snapshot()
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    temporary = f"{target}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(snapshot, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, target)
    return snapshot


def load_set(path: str | None = None) -> dict:
    """Read a lockfile written by :func:`export_set`."""
    target = path or default_lock_path()
    with open(target, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Plugin lockfile is not an object: {target}")
    return data


def diff_set(path: str | None = None) -> dict:
    """Compare a lockfile with the plugins currently on disk."""
    locked = load_set(path)
    locked_plugins = locked.get("plugins") or {}
    if not isinstance(locked_plugins, dict):
        locked_plugins = {}

    current = _snapshot()
    current_plugins = current["plugins"]

    added = sorted(set(current_plugins) - set(locked_plugins))
    removed = sorted(set(locked_plugins) - set(current_plugins))

    changed: list[dict[str, Any]] = []
    for name in sorted(set(current_plugins) & set(locked_plugins)):
        old = locked_plugins[name] if isinstance(locked_plugins[name], dict) else {}
        new = current_plugins[name]
        fields: dict[str, Any] = {}
        for field in ("version", "integrity"):
            old_value = old.get(field)
            new_value = new.get(field)
            if old_value != new_value:
                fields[field] = {"old": old_value, "new": new_value}
        if fields:
            changed.append({"name": name, "fields": fields})

    result: dict[str, Any] = {"added": added, "removed": removed, "changed": changed}
    if current.get("errors"):
        result["errors"] = current["errors"]
    return result


def verify_set(path: str | None = None) -> dict:
    """Signature status for every plugin in a lockfile, using trusted keys."""
    locked = load_set(path)
    locked_plugins = locked.get("plugins") or {}
    if not isinstance(locked_plugins, dict):
        locked_plugins = {}

    statuses: dict[str, dict[str, Any]] = {}
    unsigned: list[str] = []
    invalid: list[str] = []
    missing: list[str] = []

    for name in sorted(locked_plugins):
        plugin_dir = _resolve_plugin_dir(name)
        if not plugin_dir:
            missing.append(name)
            statuses[name] = {
                "ok": False,
                "integrity_match": False,
                "signature_valid": False,
                "reason": "missing",
                "key": "",
            }
            continue
        status = plugin_signature.verify_with_trusted(plugin_dir)
        statuses[name] = status
        if status.get("reason") == "unsigned":
            unsigned.append(name)
        elif not status.get("ok"):
            invalid.append(name)

    result = {
        "ok": all(status.get("ok") for status in statuses.values()),
        "generated_at": locked.get("generated_at", ""),
        "plugins": statuses,
        "unsigned": unsigned,
        "invalid": invalid,
        "missing": missing,
    }
    return result

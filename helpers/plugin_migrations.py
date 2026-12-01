"""Versioned data migrations for plugins.

A plugin ships ``migrations/*.py``; each module exposes ``MIGRATION_ID`` (a
string) and ``apply()``. Files run in sorted filename order, so the common
``001_add_foo.py`` naming needs no extra configuration: a module without
``MIGRATION_ID`` falls back to its filename stem.

Applied ids are recorded in ``usr/state/plugin_migrations.json``::

    {"<plugin>": {"applied": ["001_add_foo"], "updated_at": "2026-..."}}

Migrations are opportunistic: a missing plugin directory or ``migrations/``
folder yields empty results instead of an error. A failing migration stops the
run — later migrations are reported as skipped and only successes are recorded.
Migrations must be idempotent enough to be re-run after :func:`reset`; the
helper never deletes plugin data itself.
"""

from __future__ import annotations

import importlib.util
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from helpers import files, plugins as plugins_helper

STATE_FILE = "state/plugin_migrations.json"
MIGRATIONS_DIR = "migrations"


@dataclass(slots=True)
class Migration:
    id: str
    path: Path


def _state_path() -> str:
    path = files.get_abs_path("usr", STATE_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _load_state() -> dict[str, Any]:
    try:
        path = _state_path()
        if not os.path.exists(path):
            return {}
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(data: dict[str, Any]) -> None:
    path = _state_path()
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


def _entry(data: dict[str, Any], plugin: str) -> dict[str, Any]:
    entry = data.get(plugin)
    if not isinstance(entry, dict):
        entry = {}
        data[plugin] = entry
    applied = entry.get("applied")
    if not isinstance(applied, list):
        entry["applied"] = []
    return entry


def applied(plugin: str) -> list[str]:
    """Ids already applied for *plugin*, in recorded order."""
    entry = _load_state().get(plugin)
    if not isinstance(entry, dict):
        return []
    items = entry.get("applied")
    if not isinstance(items, list):
        return []
    return [str(item) for item in items]


def _migrations_dir(plugin: str) -> Path | None:
    plugin_dir = plugins_helper.find_plugin_dir(plugin)
    if not plugin_dir:
        return None
    path = Path(plugin_dir) / MIGRATIONS_DIR
    return path if path.is_dir() else None


def _load_module(migration: Migration, plugin: str):
    name = f"a0_plugin_migration_{plugin}_{abs(hash((str(migration.path), migration.path.stat().st_mtime_ns)))}"
    spec = importlib.util.spec_from_file_location(name, migration.path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load migration module: {migration.path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def discover(plugin: str) -> list[Migration]:
    """Migrations found for *plugin*, in execution order."""
    directory = _migrations_dir(plugin)
    if directory is None:
        return []
    found: list[Migration] = []
    seen: set[str] = set()
    for path in sorted(directory.glob("*.py")):
        if path.name.startswith("_") or path.name == "__init__.py":
            continue
        migration_id = path.stem
        try:
            module = _load_module(Migration(migration_id, path), plugin)
        except Exception:
            module = None
        declared = getattr(module, "MIGRATION_ID", None) if module else None
        if isinstance(declared, str) and declared.strip():
            migration_id = declared.strip()
        if migration_id in seen:
            continue
        seen.add(migration_id)
        found.append(Migration(migration_id, path))
    return found


def pending(plugin: str) -> list[str]:
    """Migrations not yet applied for *plugin*, in execution order."""
    done = set(applied(plugin))
    return [migration.id for migration in discover(plugin) if migration.id not in done]


def _callback(module: Any) -> Any:
    apply = getattr(module, "apply", None)
    if not callable(apply):
        raise AttributeError("migration module has no callable apply()")
    return apply


def run(plugin: str, dry_run: bool = False) -> dict[str, Any]:
    """Apply pending migrations for *plugin*.

    Returns ``{applied, skipped, failed, pending, dry_run}``; ``failed`` holds
    ``{id, error}`` entries. A failure stops the run: everything after it is
    reported as skipped and never recorded as applied.
    """
    migrations = discover(plugin)
    done = set(applied(plugin))
    todo = [migration for migration in migrations if migration.id not in done]
    skipped = [migration.id for migration in migrations if migration.id in done]
    result: dict[str, Any] = {
        "applied": [],
        "skipped": skipped,
        "failed": [],
        "pending": [migration.id for migration in todo],
        "dry_run": bool(dry_run),
    }
    if not todo or dry_run:
        return result

    stopped = False
    for migration in todo:
        if stopped:
            result["skipped"].append(migration.id)
            continue
        try:
            module = _load_module(migration, plugin)
            _callback(module)()
        except Exception as exc:
            result["failed"].append({"id": migration.id, "error": f"{type(exc).__name__}: {exc}"})
            stopped = True
            continue
        result["applied"].append(migration.id)
        done.add(migration.id)
        state = _load_state()
        entry = _entry(state, plugin)
        if migration.id not in entry["applied"]:
            entry["applied"].append(migration.id)
        entry["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _save_state(state)

    result["pending"] = [migration.id for migration in migrations if migration.id not in done]
    return result


def reset(plugin: str, migration_id: str | None = None) -> dict[str, Any]:
    """Forget applied state, so migrations can run again.

    Removes one id, or every id when *migration_id* is ``None``. Plugin data is
    never touched.
    """
    state = _load_state()
    entry = _entry(state, plugin)
    if migration_id is None:
        removed = list(entry["applied"])
        entry["applied"] = []
    else:
        removed = [migration_id] if migration_id in entry["applied"] else []
        entry["applied"] = [item for item in entry["applied"] if item != migration_id]
    entry["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _save_state(state)
    return {"plugin": plugin, "removed": removed, "applied": list(entry["applied"])}

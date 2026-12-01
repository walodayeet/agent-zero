"""Plugin dev reload: watch user plugin trees and hot-refresh modules/caches.

Enabled only with ``A0_PLUGIN_DEV=1``. The watcher is a daemon thread started
lazily by :func:`status`, :func:`reload_plugin` or an explicit
:func:`start_watcher` call; the polling interval comes from
``A0_PLUGIN_DEV_INTERVAL`` (default 2.0 s). Every reload is appended to
``usr/state/plugin_dev_reloads.jsonl`` as ``{ts, plugin, changed}``.

Per user plugin (``usr/plugins/<name>/``) the watch set is everything under
``extensions``, ``tools``, ``prompts``, ``api`` and ``webui`` plus
``plugin.yaml``, ``hooks.py`` and ``default_config.yaml``.

Fail-open by design: every filesystem and reload error is swallowed, because a
broken watch must never take the agent process down.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from helpers import files, plugins

WATCH_SUBDIRS = ("extensions", "tools", "prompts", "api", "webui")
WATCH_FILES = ("plugin.yaml", "hooks.py", "default_config.yaml")
STATE_FILE = "state/plugin_dev_reloads.jsonl"
DEFAULT_INTERVAL = 2.0

_TRUTHY = {"1", "true", "yes", "on"}

# path -> (mtime_ns, size, plugin name)
_snapshot: dict[str, tuple[int, int, str]] = {}
_snapshot_lock = threading.RLock()
_initialized = False
_last_reload: dict[str, Any] | None = None

_thread: threading.Thread | None = None
_thread_lock = threading.Lock()


def _enabled() -> bool:
    return os.getenv("A0_PLUGIN_DEV", "").strip().lower() in _TRUTHY


def _interval() -> float:
    try:
        value = float(os.getenv("A0_PLUGIN_DEV_INTERVAL", ""))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL
    return value if value > 0 else DEFAULT_INTERVAL


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _plugins_root() -> Path:
    return Path(files.get_abs_path(files.USER_DIR, files.PLUGINS_DIR))


def _ignore_oserror(_error: OSError) -> None:
    return None


def _collect() -> dict[str, str]:
    """Map every watched absolute path to its plugin name. Never raises."""
    mapping: dict[str, str] = {}
    try:
        candidates = sorted(
            (entry for entry in _plugins_root().iterdir() if entry.is_dir()),
            key=lambda entry: entry.name,
        )
    except OSError:
        return mapping
    for plugin_dir in candidates:
        if plugin_dir.name.startswith("."):
            continue
        name = plugin_dir.name
        for filename in WATCH_FILES:
            path = plugin_dir / filename
            try:
                if path.is_file():
                    mapping[str(path)] = name
            except OSError:
                continue
        for subdir in WATCH_SUBDIRS:
            base = plugin_dir / subdir
            try:
                if not base.is_dir():
                    continue
                for dirpath, dirnames, filenames in os.walk(base, onerror=_ignore_oserror):
                    dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                    for filename in sorted(filenames):
                        mapping[os.path.join(dirpath, filename)] = name
            except OSError:
                continue
    return mapping


def _stat(path: str) -> tuple[int, int] | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _state_path() -> Path:
    return Path(files.get_abs_path(files.USER_DIR, *STATE_FILE.split("/")))


def _record(record: dict[str, Any]) -> None:
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    except Exception:
        pass


def _refresh(names: list[str]) -> None:
    for name in names:
        try:
            plugins.refresh_plugin_modules([name])
        except Exception:
            pass
        try:
            plugins.clear_plugin_cache([name])
        except Exception:
            pass


def scan_once() -> dict[str, Any]:
    """Run one watch pass synchronously; the first pass only seeds the baseline.

    Returns ``{"ok", "checked", "changed", "plugins", "reloaded"}`` where
    ``changed`` holds the absolute paths that appeared, vanished or whose
    (mtime_ns, size) moved, and ``plugins`` the affected plugin names.
    """
    global _snapshot, _initialized, _last_reload

    result: dict[str, Any] = {
        "ok": True,
        "checked": 0,
        "changed": [],
        "plugins": [],
        "reloaded": False,
    }
    try:
        owners = _collect()
        current: dict[str, tuple[int, int, str]] = {}
        for path, name in owners.items():
            stat = _stat(path)
            if stat is not None:
                current[path] = (stat[0], stat[1], name)

        with _snapshot_lock:
            previous = dict(_snapshot)
            seeded = _initialized
            _snapshot = current
            _initialized = True

        result["checked"] = len(current)
        if not seeded:
            return result

        changed = sorted(
            path for path, value in current.items() if previous.get(path) != value
        )
        removed = sorted(path for path in previous if path not in current)
        per_plugin: dict[str, list[str]] = {}
        for path in changed:
            per_plugin.setdefault(current[path][2], []).append(path)
        for path in removed:
            per_plugin.setdefault(previous[path][2], []).append(path)

        names = sorted(per_plugin)
        result["changed"] = changed + removed
        result["plugins"] = names
        if not names:
            return result

        result["reloaded"] = True
        _refresh(names)
        stamp = _now_iso()
        for name in names:
            record = {
                "ts": stamp,
                "plugin": name,
                "changed": per_plugin[name],
            }
            _record(record)
            _last_reload = record
        try:
            print(
                f"[plugin_dev] reloaded {len(names)} plugin(s): "
                f"{', '.join(names)} ({len(result['changed'])} changed path(s))",
                flush=True,
            )
        except Exception:
            pass
        return result
    except Exception as exc:  # fail-open: never break the caller
        result["ok"] = False
        result["error"] = str(exc)
        return result


def _watch_loop() -> None:
    while _enabled():
        try:
            scan_once()
        except Exception:
            pass
        try:
            time.sleep(_interval())
        except Exception:
            time.sleep(DEFAULT_INTERVAL)


def start_watcher() -> bool:
    """Start the daemon watcher if enabled; returns True when it started now."""
    global _thread
    if not _enabled():
        return False
    with _thread_lock:
        if _thread is not None and _thread.is_alive():
            return False
        thread = threading.Thread(
            target=_watch_loop, name="a0-plugin-dev-watcher", daemon=True
        )
        _thread = thread
        try:
            thread.start()
        except Exception:
            _thread = None
            return False
    return True


def reload_plugin(plugin: str) -> dict[str, Any]:
    """Refresh modules and caches for one existing user plugin."""
    global _last_reload

    name = str(plugin or "").strip()
    if not name:
        raise ValueError("plugin is required")
    if not plugins.find_plugin_dir(name):
        raise ValueError(f"Unknown plugin: {name}")

    start_watcher()

    plugins.refresh_plugin_modules([name])
    plugins.clear_plugin_cache([name])

    record = {"ts": _now_iso(), "plugin": name, "changed": []}
    _record(record)
    _last_reload = record
    return {"ok": True, "plugin": name, "reloaded_at": record["ts"]}


def status() -> dict[str, Any]:
    """Report watcher state, starting the watcher lazily when enabled."""
    start_watcher()
    with _snapshot_lock:
        watched = len({value[2] for value in _snapshot.values()})
    return {
        "enabled": _enabled(),
        "interval_s": _interval(),
        "watched_plugins": watched,
        "last_reload": dict(_last_reload) if _last_reload else None,
    }

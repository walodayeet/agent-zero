"""Shared workdir-listing cache.

The prompt hook (`extensions/.../_75_include_workdir_extras.py`) and the boot
warmer in `run_ui.py` used to hold *separate* module objects (the dispatcher
imports extension files by path without registering them in `sys.modules`), so
the warm listing never reached the hook and the first turn after a restart paid
a fresh full-tree scan (~1.8 s). Both sides now import this module, which is a
normal `helpers.*` module and therefore a single instance.
"""

from __future__ import annotations

import os
import time

TTL_S = float(os.environ.get("A0_WORKDIR_TREE_TTL_S", "900") or "900")

# key -> (timestamp, root_mtime_ns | None, rendered listing)
CACHE: dict[tuple, tuple[float, int | None, str]] = {}


def root_signature(root: str) -> int | None:
    if not root:
        return None
    try:
        return os.stat(root).st_mtime_ns
    except OSError:
        return None


def get(key: tuple, root: str = "") -> str | None:
    hit = CACHE.get(key)
    if not hit:
        return None
    stamp, signature, value = hit
    if time.monotonic() - stamp < TTL_S or (root and signature == root_signature(root)):
        return value
    return None


def put(key: tuple, value: str, root: str = "") -> None:
    if len(CACHE) > 8:
        CACHE.clear()
    CACHE[key] = (time.monotonic(), root_signature(root), value)


def mark_stale(grace_seconds: float = 30.0) -> None:
    """Reuse a render for `grace_seconds` after a mutating tool, then rebuild."""
    now = time.monotonic()
    for key, (stamp, signature, value) in list(CACHE.items()):
        CACHE[key] = (min(stamp, now - TTL_S + grace_seconds), signature, value)

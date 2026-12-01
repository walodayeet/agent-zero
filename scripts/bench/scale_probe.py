#!/usr/bin/env python3
"""Measure saved-chat hydration cost and fail when it exceeds a budget.

Run from the repo root with the Agent Zero venv:
    .venv/bin/python scripts/bench/scale_probe.py
    .venv/bin/python scripts/bench/scale_probe.py --max-load 2.0 --max-chats 100

This is a read-only probe: it deserializes chats into a throwaway process.
Use it before/after archiving chats or changing startup hydration.
"""

from __future__ import annotations

import argparse
import os
import resource
import sys
import time
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-load", type=float, default=2.0, help="seconds")
    parser.add_argument("--max-chats", type=int, default=500)
    parser.add_argument("--eager", action="store_true", help="measure eager hydration")
    parser.add_argument(
        "--max-rss-delta", type=int, default=512, help="MiB added by hydration"
    )
    args = parser.parse_args()

    repo = Path(__file__).resolve().parents[2]
    os.chdir(repo)
    sys.path.insert(0, str(repo))

    from helpers import runtime

    runtime.initialize()
    from helpers import persist_chat

    def rss_mib() -> float:
        try:
            with open("/proc/self/statm") as handle:
                pages = int(handle.read().split()[1])
            return pages * os.sysconf("SC_PAGE_SIZE") / 1024 / 1024
        except Exception:
            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024

    chats_dir = Path("usr/chats")
    chat_files = list(chats_dir.glob("*/chat.json")) if chats_dir.exists() else []
    total_bytes = sum(p.stat().st_size for p in chat_files)

    baseline_rss = rss_mib()
    started = time.perf_counter()
    if args.eager:
        ids = persist_chat.load_tmp_chats()
        count = len(ids)
    else:
        index = persist_chat.refresh_chat_index()
        count = len(index.get("entries") or {})
    elapsed = time.perf_counter() - started
    delta_rss = max(rss_mib() - baseline_rss, 0)

    mode = "eager" if args.eager else "lazy-index"
    print(f"mode={mode} chats={count} files={len(chat_files)} bytes={total_bytes}")
    print(
        f"load_s={elapsed:.3f} rss_baseline_mib={baseline_rss:.0f} "
        f"rss_delta_mib={delta_rss:.0f}"
    )

    failures = []
    if elapsed > args.max_load:
        failures.append(f"load {elapsed:.2f}s > {args.max_load:.2f}s")
    if count > args.max_chats:
        failures.append(f"chats {count} > {args.max_chats}")
    if delta_rss > args.max_rss_delta:
        failures.append(
            f"rss delta {delta_rss:.0f}MiB > {args.max_rss_delta}MiB"
        )

    if failures:
        print("FAIL: " + "; ".join(failures))
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

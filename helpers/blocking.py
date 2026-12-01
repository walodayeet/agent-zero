"""Bounded offload of synchronous blocking work onto worker threads.

Async tools that must call a synchronous, genuinely blocking API (subprocess,
heavy filesystem work) would otherwise stall the whole agent event loop: every
other chat, stream and background task in this process shares it. Callers opt in
at the tool boundary; nothing is offloaded implicitly, so default tool semantics
and ordering stay unchanged.
"""

import asyncio
import threading

DEFAULT_MAX_CONCURRENCY = 4

_SEMAPHORES: dict[tuple[int, int], asyncio.Semaphore] = {}
_SEMAPHORES_LOCK = threading.Lock()


def _semaphore(limit: int) -> asyncio.Semaphore:
    concurrency = max(1, int(limit))
    key = (id(asyncio.get_running_loop()), concurrency)
    with _SEMAPHORES_LOCK:
        semaphore = _SEMAPHORES.get(key)
        if semaphore is None:
            semaphore = asyncio.Semaphore(concurrency)
            _SEMAPHORES[key] = semaphore
        return semaphore


async def run_blocking(func, *args, limit: int = DEFAULT_MAX_CONCURRENCY, **kwargs):
    """Run ``func`` in a worker thread, bounded across the whole process.

    Errors and return values propagate unchanged, so callers keep their existing
    error handling.
    """
    async with _semaphore(limit):
        return await asyncio.to_thread(func, *args, **kwargs)

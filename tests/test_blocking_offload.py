import asyncio
import time

import pytest

from helpers import blocking


def _blocking_call(seconds: float, value: str = "done") -> str:
    time.sleep(seconds)
    return value


@pytest.mark.asyncio
async def test_blocking_call_runs_off_the_event_loop():
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.01)

    task = asyncio.create_task(ticker())
    try:
        result = await blocking.run_blocking(_blocking_call, 0.2, "value")
    finally:
        task.cancel()
    assert result == "value"
    # A 200 ms synchronous sleep would starve the loop completely.
    assert ticks >= 5


@pytest.mark.asyncio
async def test_errors_propagate_unchanged():
    def boom():
        raise ValueError("blocked call failed")

    with pytest.raises(ValueError, match="blocked call failed"):
        await blocking.run_blocking(boom)


@pytest.mark.asyncio
async def test_concurrency_is_bounded(monkeypatch):
    running = 0
    peak = 0

    def tracked():
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        time.sleep(0.05)
        running -= 1
        return "ok"

    await asyncio.gather(*(blocking.run_blocking(tracked, limit=2) for _ in range(6)))
    assert peak <= 2


@pytest.mark.asyncio
async def test_office_helpers_offload_blocking_libreoffice(monkeypatch):
    from plugins._office.helpers import libreoffice

    seen = {}

    def fake_validate_docx(path):
        seen["path"] = path
        return {"ok": True}

    monkeypatch.setattr(libreoffice, "validate_docx", fake_validate_docx)
    assert await libreoffice.avalidate_docx("doc.docx") == {"ok": True}
    assert seen["path"] == "doc.docx"

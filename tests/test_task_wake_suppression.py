"""Stop must silence background wakes; the next user message re-arms them."""

from types import SimpleNamespace

from helpers import task_runtime


def _ctx():
    data = {}
    sent = []
    return SimpleNamespace(
        get_data=lambda key: data.get(key),
        set_data=lambda key, value: data.__setitem__(key, value),
        communicate=lambda msg, only_if_idle=False: (sent.append(msg), True)[1],
        sent=sent,
        _data=data,
    ), data


def test_stop_suppresses_and_clears_wakes():
    ctx, data = _ctx()
    task_runtime._queue_pending_wake(ctx, "job-1")
    assert data[task_runtime.PENDING_WAKES_KEY] == ["job-1"]

    task_runtime.clear_pending_wakes(ctx)
    task_runtime.suppress_wakes(ctx)

    assert data[task_runtime.PENDING_WAKES_KEY] == []
    task_runtime._queue_pending_wake(ctx, "job-2")
    assert data[task_runtime.PENDING_WAKES_KEY] == [], "queued a wake while stopped"
    assert task_runtime._wake_for_tasks(ctx, ["job-3"]) is False

    task_runtime.resume_wakes(ctx)
    task_runtime._queue_pending_wake(ctx, "job-4")
    assert data[task_runtime.PENDING_WAKES_KEY] == ["job-4"]


def test_reset_clears_suppression():
    """Reset means fresh chat: stale stop-suppression must not survive it."""
    from initialize import initialize_agent
    from agent import AgentContext

    ctx = AgentContext(config=initialize_agent(), id="reset-wakes", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        task_runtime.suppress_wakes(ctx)
        task_runtime._queue_pending_wake(ctx, "job-x")
        ctx.reset()
        assert task_runtime.wakes_suppressed(ctx) is False
        assert ctx.get_data(task_runtime.PENDING_WAKES_KEY) in (None, [])
    finally:
        AgentContext.remove(ctx.id)


def test_delivered_task_leaves_no_pending_wake():
    ctx, data = _ctx()
    task_runtime._queue_pending_wake(ctx, "task-aaaa")
    task_runtime._queue_pending_wake(ctx, "task-bbbb")

    task_runtime.drop_pending_wake(ctx, "task-aaaa")

    assert data[task_runtime.PENDING_WAKES_KEY] == ["task-bbbb"]


def test_wake_chain_is_bounded_and_resets_after_idle():
    """Runaway autonomous wakes stop after MAX_WAKE_CHAIN, then reset when idle."""
    import time as _time

    ctx, data = _ctx()
    allowed = sum(1 for _ in range(task_runtime.MAX_WAKE_CHAIN) if task_runtime._wake_chain_allows(ctx))
    assert allowed == task_runtime.MAX_WAKE_CHAIN
    assert task_runtime._wake_chain_allows(ctx) is False

    data[task_runtime.WAKE_CHAIN_KEY] = {"count": task_runtime.MAX_WAKE_CHAIN, "at": _time.time() - 31}
    assert task_runtime._wake_chain_allows(ctx) is True


def test_capped_wake_keeps_the_completion_queued(monkeypatch):
    """A capped wake must requeue, not silently drop the finished task."""
    ctx, data = _ctx()
    task_runtime._queue_pending_wake(ctx, "task-capped")

    monkeypatch.setattr(task_runtime, "_wake_for_tasks", lambda *a, **k: False)
    import asyncio

    delivered = asyncio.run(task_runtime.flush_pending_wakes(ctx))

    assert delivered is False
    assert data[task_runtime.PENDING_WAKES_KEY] == ["task-capped"], "completion was dropped"


def test_capped_completion_is_delivered_after_the_window():
    """The completion deferred by the cap must be announced once the window resets."""
    import asyncio
    import time as _time

    ctx, data = _ctx()
    data[task_runtime.WAKE_CHAIN_KEY] = {"count": task_runtime.MAX_WAKE_CHAIN, "at": _time.time()}
    task_runtime._queue_pending_wake(ctx, "task-deferred")

    assert asyncio.run(task_runtime.flush_pending_wakes(ctx)) is False
    assert data[task_runtime.PENDING_WAKES_KEY] == ["task-deferred"]

    data[task_runtime.WAKE_CHAIN_KEY] = {"count": task_runtime.MAX_WAKE_CHAIN, "at": _time.time() - 31}
    assert asyncio.run(task_runtime.flush_pending_wakes(ctx)) is True
    assert data[task_runtime.PENDING_WAKES_KEY] == []
    assert ctx.sent, "the deferred completion was never announced"


def test_capped_completion_arrives_without_a_new_user_message(monkeypatch):
    """A deferred wake fires on its own once the chain window expires."""
    import asyncio
    import time as _time

    monkeypatch.setattr(task_runtime, "WAKE_CHAIN_WINDOW", 0.05)
    ctx, data = _ctx()

    async def scenario():
        data[task_runtime.WAKE_CHAIN_KEY] = {
            "count": task_runtime.MAX_WAKE_CHAIN,
            "at": _time.time(),
        }
        task_runtime._queue_pending_wake(ctx, "task-late")

        assert await task_runtime.flush_pending_wakes(ctx) is False
        assert data[task_runtime.PENDING_WAKES_KEY] == ["task-late"]

        await asyncio.sleep(1.3)  # retry sleeps WAKE_CHAIN_WINDOW + 1

        assert ctx.sent, "deferred completion was never announced"
        assert data[task_runtime.PENDING_WAKES_KEY] == []

    asyncio.run(scenario())

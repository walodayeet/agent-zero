"""Regression tests for ``helpers.status_step.emit_step``.

The end-of-turn plugins (memory distill, LCM turn node, turn digest, skill
evidence) all do real work after the answer is final. ``StatusStep`` cannot be
used there: the turn is already finished, so ``_is_active()`` returns False and
``complete()`` discards the terminal state, which left the work invisible in the
chat UI. ``emit_step`` writes the finished item directly.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from helpers.status_step import StatusStep, emit_step


class FakeItem:
    def __init__(self, **kw):
        self.type = kw.get("type")
        self.heading = kw.get("heading")
        self.content = kw.get("content")
        self.kvps = dict(kw.get("kvps") or {})

    def update(self, **kw):
        for key, value in kw.items():
            if key == "kvps":
                self.kvps = value
            else:
                setattr(self, key, value)


class FakeLog:
    def __init__(self):
        self.guid = "guid-1"
        self.items: list[FakeItem] = []

    def log(self, **kw):
        item = FakeItem(**kw)
        self.items.append(item)
        return item


class FakeContext:
    def __init__(self):
        self.id = "CTX-EMIT"
        self.log = FakeLog()


def test_emit_step_writes_finished_info_item():
    context = FakeContext()
    item = emit_step(
        context,
        heading="Memory distill",
        content="2 facts stored",
        kvps={"written": 2},
    )
    assert item is not None
    assert context.log.items[-1] is item
    assert item.type == "info", "util items after a root response render standalone"
    assert item.heading == "Memory distill"
    assert item.content == "2 facts stored"
    assert item.kvps["written"] == 2
    assert item.kvps["finished"] is True
    assert item.kvps["status"] == "completed"


def test_emit_step_never_raises_without_a_context():
    assert emit_step(None, "heading") is None
    assert emit_step(object(), "heading") is None


def test_emit_step_survives_a_broken_log():
    class BrokenLog:
        guid = "g"

        def log(self, **kw):
            raise RuntimeError("log is gone")

    context = FakeContext()
    context.log = BrokenLog()
    assert emit_step(context, "heading", "content") is None


def test_status_step_still_noops_after_the_turn_ended():
    """Documents why emit_step exists: complete() loses state post-turn."""
    import agent as agentmod

    context = FakeContext()
    real_get = getattr(agentmod.AgentContext, "get", None)
    agentmod.AgentContext.get = staticmethod(lambda cid: context)
    try:
        agent = type("FakeAgent", (), {})()
        agent.context = context
        agent._turn_active = False
        agent._turn_started = 1.0
        agent.loop_data = object()
        step = StatusStep(agent=agent, heading="probe", content="x", type="info")
        step.complete(content="done", kvps={"rows": 3})
        item = context.log.items[-1]
        assert item.content == "x", "product content was never applied"
        assert item.kvps.get("finished") is not True
    finally:
        if real_get is not None:
            agentmod.AgentContext.get = staticmethod(real_get)

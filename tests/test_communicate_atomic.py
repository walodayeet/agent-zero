"""Two concurrent sends must start one turn; the second becomes an intervention."""

import threading

from agent import AgentContext, UserMessage
from initialize import initialize_agent


class _Task:
    def __init__(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def kill(self):
        self.alive = False


def test_second_message_intervenes_instead_of_starting_a_turn():
    ctx = AgentContext(config=initialize_agent(), id="atomic-comm", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        started = []
        task = _Task()
        ctx.run_task = lambda *a, **k: (started.append(1), task)[1]

        first = ctx.communicate(UserMessage("one"))
        second = ctx.communicate(UserMessage("two"))

        assert len(started) == 1, "the second message must not start another turn"
        assert first is second is task
        assert ctx.get_agent().intervention is not None
    finally:
        AgentContext.remove(ctx.id)

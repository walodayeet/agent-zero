"""A reset chat must not inherit a queued backlog."""

from agent import AgentContext
from helpers import message_queue as mq
from initialize import initialize_agent


def test_reset_clears_the_message_queue():
    ctx = AgentContext(config=initialize_agent(), id="reset-queue", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        mq.add(ctx, "first")
        mq.add(ctx, "second")
        assert mq.has_queue(ctx)

        ctx.reset()

        assert mq.get_queue(ctx) == []
        assert mq.has_queue(ctx) is False
        # The client mirror must be cleared too, or ghost queued rows persist.
        assert ctx.get_output_data("message_queue") in (None, [])
        # What the client actually receives (AgentContext.output() merges output_data).
        assert ctx.output().get("message_queue") in (None, [])
    finally:
        AgentContext.remove(ctx.id)

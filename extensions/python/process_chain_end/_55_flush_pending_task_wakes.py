import asyncio

from agent import AgentContext, Agent, LoopData
from helpers import task_runtime
from helpers.extension import Extension


class FlushPendingTaskWakes(Extension):
    """Deliver task-completion wakes that landed while a turn was still running."""

    async def execute(self, loop_data: LoopData = LoopData(), **kwargs):
        if not self.agent:
            return
        # No agent-number gate: subordinate contexts (A1+) own their own tasks and
        # queue their own wakes, so they must flush too.
        context = self.agent.context
        if not getattr(context, "get_data", None):
            return
        if not context.get_data(task_runtime.PENDING_WAKES_KEY):
            return
        asyncio.create_task(self._delayed_flush(context))

    async def _delayed_flush(self, context: AgentContext) -> None:
        # Let the current chain finish unwinding before checking idleness; the
        # queued ids stay in context data, so a still-busy context is retried on
        # the next turn end instead of losing the wake.
        waited = 0.0
        while not task_runtime._context_idle(context) and waited < 60:
            await asyncio.sleep(0.1)
            waited += 0.1
        if task_runtime._context_idle(context):
            await task_runtime.flush_pending_wakes(context)

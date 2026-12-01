"""Clear the "agent is working" progress flag at the very end of a turn.

Ordering is the whole point of this file running at `_99`: several plugins emit
an informational step from their own `monologue_end` hook (LCM turn node,
skill self-evolve, subagent status), and every logged step calls
`Log.set_progress(..., active=True)` by default. While this extension ran at
`_90` it was overtaken by `_90_lcm_turn_node` / `_95_subagent_status`, so
`log_progress_active` stayed `True` forever after a turn -- the WebUI then never
rendered the END badge, the final step count, or the duration, and the composer
showed a permanently "working" state.
"""

from helpers.extension import Extension
from agent import LoopData


class WaitingForInputMsg(Extension):

    async def execute(self, loop_data: LoopData = LoopData(), **kwargs):
        if not self.agent:
            return

        # Only the top-level chat owns the composer placeholder / turn flag.
        if self.agent.number == 0:
            self.agent.context.log.set_initial_progress()

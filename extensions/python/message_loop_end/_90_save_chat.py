from helpers.extension import Extension
from agent import LoopData, AgentContextType
from helpers import persist_chat


class SaveChat(Extension):
    async def execute(self, loop_data: LoopData = LoopData(), **kwargs):
        if not self.agent:
            return

        # Skip saving BACKGROUND contexts as they should be ephemeral
        if self.agent.context.type == AgentContextType.BACKGROUND:
            return

        # Disk write + fsync run on a worker thread so the event loop keeps
        # streaming; the per-context lock keeps successive writes in order.
        await persist_chat.save_tmp_chat_async(self.agent.context)

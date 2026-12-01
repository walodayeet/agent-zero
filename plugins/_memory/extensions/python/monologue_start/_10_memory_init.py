from helpers.extension import Extension
from agent import LoopData


class MemoryInit(Extension):

    async def execute(self, loop_data: LoopData = LoopData(), **kwargs):
        if not self.agent:
            return
        # Memory tools initialize lazily on first use. Skip the expensive
        # vector/embedding bootstrap when automatic recall/memorization is off.
        try:
            from helpers import plugins
            cfg = plugins.get_plugin_config("_memory", agent=self.agent) or {}
            if not cfg.get("memory_recall_enabled", True) and not cfg.get("memory_memorize_enabled", True):
                return
        except Exception:
            pass
        # Import only when the feature is actually enabled: the vector/embedding
        # stack costs seconds to import and is dead weight when recall and
        # memorization are both disabled.
        from plugins._memory.helpers import memory
        db = await memory.Memory.get(self.agent)

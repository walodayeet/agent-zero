"""Finalize the live answer bubble when a turn ends without the `response` tool.

Native commentary is written with ``kvps.finished = False`` and only
``tools/response.py`` flips it to True. A turn that dies earlier (tool guard block,
stream stall, exception, intervention) used to leave the bubble pending forever:
the WebUI keeps it on the plain-text path and the process group never reaches END.
"""
from __future__ import annotations

from helpers.extension import Extension


class FinalizeAnswerBubble(Extension):
    async def execute(self, loop_data=None, **kwargs):
        if not self.agent or loop_data is None:
            return
        try:
            from agent import get_response_item

            item = get_response_item(loop_data)
            if item is None:
                return
            kvps = getattr(item, "kvps", None) or {}
            if kvps.get("finished") is not False:
                return
            if not str(getattr(item, "content", "") or "").strip():
                return
            item.update(
                kvps={**kvps, "finished": True},
                heading=f"icon://chat {self.agent.agent_name}: Responding",
            )
        except Exception:
            pass

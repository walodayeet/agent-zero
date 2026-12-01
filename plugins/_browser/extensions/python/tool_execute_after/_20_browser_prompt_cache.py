"""Drop the browser prompt caches after a browser tool touched a tab.

The extras block is cached per context (negative for 60 s, positive for 30 s)
so prompt iterations do not pay three IPC round-trips each. Any browser action
can change what the listing reports, so invalidate instead of waiting for the
TTL: the model must see the tab it just opened on its very next iteration.
"""

from __future__ import annotations

from typing import Any

from helpers.extension import Extension


class BrowserPromptCacheInvalidate(Extension):
    async def execute(
        self,
        tool_name: str = "",
        **kwargs: Any,
    ):
        name = str(tool_name or "")
        if not name.startswith("browser"):
            return
        if not self.agent:
            return
        from plugins._browser.extensions.python.message_loop_prompts_after import (
            _20_browser_context as extras,
        )

        context_id = self.agent.context.id
        extras._EMPTY_CACHE.pop(context_id, None)
        for key in list(extras._BLOCK_CACHE):
            if key.startswith(f"{context_id}|"):
                extras._BLOCK_CACHE.pop(key, None)

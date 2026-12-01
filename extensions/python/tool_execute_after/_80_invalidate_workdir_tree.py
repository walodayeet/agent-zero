"""Drop the workdir-tree prompt cache after a tool that can change the workdir.

``IncludeWorkdirExtras`` renders the workdir listing for the model and caches it
for ``A0_WORKDIR_TREE_TTL_S`` (default 120 s) because the scan costs ~1 s. The TTL
alone means the model can be shown a listing from before a file it just wrote.
Invalidating on the tools that actually mutate files keeps the listing fresh and
lets the TTL stay long (fewer scans on the prompt path).
"""

from __future__ import annotations

from typing import Any

from helpers.extension import Extension


#: Tools that may create/modify/delete workdir content. Anything else (search,
#: browser, memory, scheduler, …) leaves the tree alone and keeps the cache.
MUTATING_TOOLS = frozenset(
    {
        "text_editor",
        "code_execution_tool",
        "document_store",
        "file_editor",
        "files",
        "parallel",
        "subagents",
    }
)


#: How long a listing edited by a tool may still be shown before the rescan.
STALE_GRACE_S = 60.0


class InvalidateWorkdirTree(Extension):
    async def execute(
        self, response: Any = None, tool_name: str | None = None, **kwargs: Any
    ) -> None:
        name = str(tool_name or "").strip()
        if not name:
            return
        if name not in MUTATING_TOOLS and not name.startswith(("file_", "office_")):
            return
        try:
            import time

            from extensions.python.message_loop_prompts_after import (
                _75_include_workdir_extras as extras,
            )

            # Mark stale, do not drop: the scan costs ~1 s, so a tool-using turn
            # would otherwise rescan on every iteration. The listing is reused for
            # at most STALE_GRACE_S after the edit, then rebuilt once.
            now = time.monotonic()
            for key, (stamp, signature, value) in list(extras._TREE_CACHE.items()):
                extras._TREE_CACHE[key] = (
                    min(stamp, now - extras._TREE_TTL_S + STALE_GRACE_S),
                    signature,
                    value,
                )
        except Exception:
            pass

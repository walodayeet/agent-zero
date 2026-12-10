from __future__ import annotations

import time
from typing import Any

from agent import LoopData
from helpers import tool_policy
from helpers.extension import Extension
from plugins._browser.helpers.runtime import get_runtime


_EMPTY_CACHE: dict[str, float] = {}
# Per-context negative cache: with no browser runtime (or no open tab) every
# prompt iteration paid the runtime probe (~40-200 ms). 60 s keeps a freshly
# opened tab appearing within one turn while removing the per-iteration cost.
_EMPTY_TTL_S = 60.0
#: (context id + profile) -> (listing signature, rendered block, built at).
#: `list` is cheap, but `state` and `content` are three IPC round-trips each and
#: the page document can be large: rebuilding them on every prompt iteration cost
#: 0.13-0.18 s per iteration. The listing signature still changes the moment a
#: tab is opened, closed or navigated, so ids/urls never go stale.
_BLOCK_CACHE: dict[str, tuple[str, str, float]] = {}
_BLOCK_TTL_S = 30.0


class BrowserContextExtras(Extension):
    async def execute(
        self,
        loop_data: LoopData = LoopData(),
        **kwargs: Any,
    ):
        if not self.agent:
            return

        context_id = self.agent.context.id
        if time.monotonic() < _EMPTY_CACHE.get(context_id, 0.0):
            return
        runtime = await get_runtime(context_id, create=False)
        if not runtime:
            _EMPTY_CACHE[context_id] = time.monotonic() + _EMPTY_TTL_S
            return
        if not tool_policy.resolve_tool(self.agent, "browser", action="list").allowed:
            return

        try:
            # v3's browser guest takes no restore/touch options on `list`; the
            # outer client already short-circuits the idle case without starting
            # a browser.
            listing = await runtime.call("list")
        except Exception:
            return

        browsers = listing.get("browsers") or []
        if not browsers:
            _EMPTY_CACHE[context_id] = time.monotonic() + _EMPTY_TTL_S
            return

        rows = ["browser id|url|title"]
        for browser in browsers:
            rows.append(
                f"{browser.get('id')}|{browser.get('currentUrl', '')}|{browser.get('title', '')}"
            )

        last_id = listing.get("last_interacted_browser_id")
        # Permissions are part of the cache key: the same listing renders a
        # different block (and reads different actions) per policy.
        can_state = bool(tool_policy.resolve_tool(self.agent, "browser", action="state").allowed)
        can_content = bool(tool_policy.resolve_tool(self.agent, "browser", action="content").allowed)
        cache_key = f"{context_id}|{getattr(getattr(self.agent, 'config', None), 'profile', '')}"
        signature = (
            "\n".join(rows)
            + f"|last={last_id}|state={can_state}|content={can_content}"
        )
        cached = _BLOCK_CACHE.get(cache_key)
        if (
            cached
            and cached[0] == signature
            and time.monotonic() - cached[2] < _BLOCK_TTL_S
        ):
            loop_data.extras_temporary["browser_context"] = cached[1]
            return

        section = ["currently open web browsers", "\n".join(rows)]
        if last_id and can_state and can_content:
            try:
                state = await runtime.call("state", last_id)
                content = await runtime.call("content", last_id, None)
                document = content.get("document") if isinstance(content, dict) else ""
                if document:
                    section.extend(
                        [
                            "",
                            "last interacted web browser",
                            f"browser id|url|title\n{state.get('id')}|{state.get('currentUrl', '')}|{state.get('title', '')}",
                            "page content↓",
                            str(document),
                        ]
                    )
            except Exception:
                pass

        block = "\n".join(section)
        _BLOCK_CACHE[cache_key] = (signature, block, time.monotonic())
        loop_data.extras_temporary["browser_context"] = block

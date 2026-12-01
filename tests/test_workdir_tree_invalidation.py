"""The workdir listing shown to the model must not outlive a tool that edits it."""

import os
from unittest.mock import MagicMock
import pytest


def test_workdir_tree_cache_is_dropped_after_a_mutating_tool():
    import asyncio

    from extensions.python.message_loop_prompts_after import (
        _75_include_workdir_extras as extras,
    )
    from extensions.python.tool_execute_after import (
        _80_invalidate_workdir_tree as invalidator,
    )

    import time

    stamp = time.monotonic()
    extras._TREE_CACHE[("key",)] = (stamp, None, "stale listing")
    hook = invalidator.InvalidateWorkdirTree(agent=MagicMock())
    asyncio.run(hook.execute(response=None, tool_name="text_editor"))

    # Reserved for at most the grace window, then rebuilt once.
    new_stamp, _signature, value = extras._TREE_CACHE[("key",)]
    assert value == "stale listing"
    assert new_stamp < stamp
    assert stamp - new_stamp >= invalidator.STALE_GRACE_S - 5


def test_read_only_tools_keep_the_cache():
    import asyncio

    from extensions.python.message_loop_prompts_after import (
        _75_include_workdir_extras as extras,
    )
    from extensions.python.tool_execute_after import (
        _80_invalidate_workdir_tree as invalidator,
    )

    extras._TREE_CACHE[("key",)] = (0.0, None, "listing")
    hook = invalidator.InvalidateWorkdirTree(agent=MagicMock())
    asyncio.run(hook.execute(response=None, tool_name="memory_recall"))

    assert extras._TREE_CACHE


def test_stale_entry_is_reused_when_the_root_is_unchanged(tmp_path):
    """Past the TTL, an untouched root is not rescanned."""
    import asyncio

    from extensions.python.message_loop_prompts_after import (
        _75_include_workdir_extras as extras,
    )

    root = tmp_path / "work"
    root.mkdir()
    calls = {"n": 0}

    async def render():
        calls["n"] += 1
        return f"render {calls['n']}"

    key = ("workdir", str(root))
    assert asyncio.run(extras._cached_tree(key, render, root=str(root))) == "render 1"

    # Expire the entry by age, leave the root untouched.
    extras._TREE_CACHE[key] = (
        extras._TREE_CACHE[key][0] - extras._TREE_TTL_S - 1,
        extras._TREE_CACHE[key][1],
        extras._TREE_CACHE[key][2],
    )
    assert asyncio.run(extras._cached_tree(key, render, root=str(root))) == "render 1"
    assert calls["n"] == 1


def test_expired_entry_with_a_moved_root_is_rescanned(tmp_path):
    import asyncio

    from extensions.python.message_loop_prompts_after import (
        _75_include_workdir_extras as extras,
    )

    root = tmp_path / "work"
    root.mkdir()
    calls = {"n": 0}

    async def render():
        calls["n"] += 1
        return f"render {calls['n']}"

    key = ("workdir", str(root))
    assert asyncio.run(extras._cached_tree(key, render, root=str(root))) == "render 1"

    stamp, _sig, value = extras._TREE_CACHE[key]
    extras._TREE_CACHE[key] = (stamp - extras._TREE_TTL_S - 1, _sig, value)
    future = int(extras._root_signature(str(root)) or 0) + 1_000_000_000
    os.utime(root, ns=(future, future))
    assert asyncio.run(extras._cached_tree(key, render, root=str(root))) == "render 2"
    assert calls["n"] == 2

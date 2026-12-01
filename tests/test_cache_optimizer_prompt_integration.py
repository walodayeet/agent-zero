from __future__ import annotations

import asyncio
import json
import os
import tempfile
import uuid
from pathlib import Path

import pytest
from langchain_core.messages import SystemMessage
from langchain_core.prompts import ChatPromptTemplate

from agent import AgentConfig, AgentContext, AgentContextType
from helpers import history as history_module
from helpers import persist_chat, plugins, runtime, tokens
from usr.plugins.a0_cache_optimizer.extensions.python.message_loop_prompts_after._90_cache_optimizer import CacheOptimizer


@pytest.mark.asyncio
async def test_real_saved_results_are_bounded_only_in_request_copy(tmp_path, monkeypatch):
    # runtime.initialize() seeds launcher defaults into os.environ (A0_PRELOAD_WAIT,
    # A0_EMBEDDING_BACKEND, NO_PROXY); monkeypatch cannot see those writes, so
    # snapshot and restore them or later startup tests inherit a 0s preload budget.
    _env_before = {
        key: os.environ.get(key)
        for key in ("A0_PRELOAD_WAIT", "A0_EMBEDDING_BACKEND", "NO_PROXY", "no_proxy")
    }
    runtime.initialize()
    old_args = dict(runtime.args)
    runtime.args.clear()
    runtime.args["dockerized"] = "false"
    message_dir = Path(tempfile.mkdtemp(prefix=f"a0-cache-opt-{uuid.uuid4().hex[:8]}-")) / "messages"
    monkeypatch.setattr(persist_chat, "get_chat_msg_files_folder", lambda _ctx: str(message_dir))
    monkeypatch.setattr(
        "extensions.python.hist_add_tool_result._90_save_tool_call_file.persist_chat.get_chat_msg_files_folder",
        lambda _ctx: str(message_dir),
    )

    original_config = plugins.get_plugin_config
    lcm_dir = str(tmp_path / "lcm")
    def config(name, *args, **kwargs):
        if name == "a0_lcm":
            # Keep this test's turns out of the user's LCM database.
            return {"data_dir": lcm_dir}
        if name == "a0_cache_optimizer":
            return {
                "enabled": True,
                "max_inline_tool_result_chars": 8000,
                "preview_chars": 100,
                "keep_recent_tool_results": 2,
            }
        return original_config(name, *args, **kwargs)

    monkeypatch.setattr(plugins, "get_plugin_config", config)
    ctx = AgentContext(
        config=AgentConfig(
            profile="agent0", knowledge_subdirs=["custom", "default"],
            mcp_servers='{"mcpServers": {}}',
        ),
        id=f"cache-opt-test-{uuid.uuid4().hex[:8]}",
        type=AgentContextType.USER,
        set_current=False,
    )
    try:
        agent = ctx.agent0
        for idx in range(3):
            agent.hist_add_tool_result("search_engine", chr(ord("A") + idx) * 12000)

        persisted = [
            message.content for message in agent.history.all_messages()
            if isinstance(message.content, dict) and "tool_result" in message.content
        ]
        assert len(persisted) == 3
        assert all(len(item["tool_result"]) == 12000 and item.get("file") for item in persisted)
        from helpers import files
        assert all(files.exists(item["file"]) for item in persisted)

        # Exercise actual Agent.prepare_prompt extension dispatch with a scoped
        # plugin loader. Toggle only this test agent's config off/on; live config
        # stays disabled and provider is never called.
        from helpers import extension
        from usr.plugins.a0_cache_optimizer.extensions.python.message_loop_prompts_after._90_cache_optimizer import CacheOptimizer
        from agent import LoopData
        state = {"enabled": False}
        monkeypatch.setattr(
            plugins,
            "get_plugin_config",
            lambda name, *args, **kwargs: (
                {"enabled": state["enabled"], "max_inline_tool_result_chars": 8000,
                 "preview_chars": 100, "keep_recent_tool_results": 2}
                if name == "a0_cache_optimizer" else original_config(name, *args, **kwargs)
            ),
        )
        original_loader = extension._get_extension_classes
        monkeypatch.setattr(
            extension,
            "_get_extension_classes",
            lambda point, agent=None, **kw: [CacheOptimizer]
            if point == "message_loop_prompts_after" else [],
        )
        async def simple_system_prompt(_loop_data):
            return ["Stable system instructions."]
        agent.get_system_prompt = simple_system_prompt
        agent.read_prompt = lambda name, **kw: (
            "[PROTOCOL]\\n" + json.dumps(kw.get("protocol", {}))
            if name == "agent.context.protocol.md"
            else "[EXTRAS]\\n" + json.dumps(kw.get("extras", {}))
        )
        state["enabled"] = False
        agent._system_prompt_cache = None
        baseline_prompt = await agent.prepare_prompt(LoopData())
        baseline_text = ChatPromptTemplate.from_messages(baseline_prompt).format()
        state["enabled"] = True
        agent._system_prompt_cache = None
        optimized_loop = LoopData()
        optimized_prompt = await agent.prepare_prompt(optimized_loop)
        optimized_text = ChatPromptTemplate.from_messages(optimized_prompt).format()
        bounded_results = [
            message["content"] for message in optimized_loop.history_output
            if isinstance(message, dict)
            and isinstance(message.get("content"), dict)
            and "tool_result" in message["content"]
        ]
        assert len(bounded_results) == 3
        assert len(bounded_results[0]["tool_result"]) < 300
        assert "messages/1.txt" in bounded_results[0]["tool_result"]
        assert len(bounded_results[1]["tool_result"]) == 12000
        assert len(bounded_results[2]["tool_result"]) == 12000
        assert tokens.approximate_tokens(optimized_text) < tokens.approximate_tokens(baseline_text)
        # Persisted Agent history remains intact; only request-local copy changed.
        assert all(len(item["tool_result"]) == 12000 for item in persisted)
        assert all(len(item.content["tool_result"]) == 12000 for item in agent.history.all_messages() if isinstance(item.content, dict) and "tool_result" in item.content)
    finally:
        AgentContext.remove(ctx.id)
        runtime.args.clear()
        runtime.args.update(old_args)
        for key, value in _env_before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

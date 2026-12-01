from types import SimpleNamespace

import pytest

from helpers import responses_history


def _patch_config(monkeypatch, chat_cfg, fallback=(), provider_cfg=None):
    from plugins._model_config.helpers import model_config as model_config_module
    import models as models_module

    monkeypatch.setattr(model_config_module, "get_chat_model_config", lambda _agent=None: chat_cfg)
    monkeypatch.setattr(
        model_config_module, "get_chat_fallback_configs", lambda _agent=None: list(fallback)
    )
    monkeypatch.setattr(
        models_module, "get_provider_config", lambda *_a, **_k: provider_cfg or {}
    )


def test_chat_only_turns_do_not_need_the_replay_snapshot(monkeypatch):
    _patch_config(monkeypatch, {"provider": "openai", "kwargs": {"a0_api_mode": "chat"}})
    assert responses_history.uses_responses_api(SimpleNamespace()) is False


def test_responses_primary_key_keeps_the_snapshot(monkeypatch):
    _patch_config(
        monkeypatch, {"provider": "openai", "kwargs": {"a0_api_mode": "responses"}}
    )
    assert responses_history.uses_responses_api(SimpleNamespace()) is True


def test_responses_fallback_candidate_keeps_the_snapshot(monkeypatch):
    _patch_config(
        monkeypatch,
        {"provider": "openai", "kwargs": {"a0_api_mode": "chat"}},
        fallback=[{"provider": "openai", "kwargs": {"a0_api_mode": "response"}}],
    )
    assert responses_history.uses_responses_api(SimpleNamespace()) is True


def test_provider_default_mode_is_honoured(monkeypatch):
    _patch_config(
        monkeypatch,
        {"provider": "openai"},
        provider_cfg={"kwargs": {"a0_api_mode": "responses"}},
    )
    assert responses_history.uses_responses_api(SimpleNamespace()) is True


def test_ambiguous_configuration_keeps_the_snapshot(monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("config unavailable")

    from plugins._model_config.helpers import model_config as model_config_module

    monkeypatch.setattr(model_config_module, "get_chat_model_config", boom)
    assert responses_history.uses_responses_api(SimpleNamespace()) is True


@pytest.mark.asyncio
async def test_prepare_prompt_records_replay_state_only_for_responses(monkeypatch):
    from agent import Agent, LoopData

    calls = []
    monkeypatch.setattr(
        responses_history,
        "remember_prompt",
        lambda *args, **kwargs: calls.append(args[0]),
    )
    state = {"responses": False}
    monkeypatch.setattr(
        responses_history, "uses_responses_api", lambda _agent: state["responses"]
    )

    agent = object.__new__(Agent)
    agent.context = SimpleNamespace(log=SimpleNamespace(set_progress=lambda *_a, **_k: None))
    agent.data = {}
    loop = LoopData()
    loop.history_output = []
    loop.system = ["System"]
    agent.loop_data = loop
    agent._system_prompt_cache = ["System"]

    async def no_extensions(*_args, **_kwargs):
        return None

    import agent as agent_module

    monkeypatch.setattr(agent_module.extension, "call_extensions_async", no_extensions)
    agent.history = SimpleNamespace(
        output=lambda: [], all_messages=lambda: []
    )
    agent.read_prompt = lambda *_a, **_k: ""
    agent.get_system_prompt = lambda *_a, **_k: ["System"]

    loop.params_temporary = {}
    from langchain_core.prompts import ChatPromptTemplate

    chat_prompt = await Agent.prepare_prompt.__wrapped__(agent, loop_data=loop)
    assert calls == []
    assert "responses_history" not in loop.params_temporary

    state["responses"] = True
    responses_prompt = await Agent.prepare_prompt.__wrapped__(agent, loop_data=loop)
    assert calls == [loop]

    # Gating replays bookkeeping only; prompt assembly must stay byte-identical.
    render = lambda prompt: ChatPromptTemplate.from_messages(prompt).format()
    assert render(chat_prompt) == render(responses_prompt)
    assert [type(message).__name__ for message in chat_prompt] == [
        type(message).__name__ for message in responses_prompt
    ]
    for message in chat_prompt:
        assert not message.additional_kwargs and not getattr(message, "tool_calls", None)


@pytest.mark.asyncio
async def test_responses_turn_still_prepares_replay_after_prompt_build(monkeypatch):
    """The chat-only shortcut must never strip replay input from a Responses turn."""
    from types import SimpleNamespace

    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_core.prompts import ChatPromptTemplate

    from agent import Agent, LoopData
    from helpers import secrets
    from models import LiteLLMChatWrapper

    _patch_config(monkeypatch, {"provider": "openai", "kwargs": {"a0_api_mode": "responses"}})
    monkeypatch.setattr(
        secrets, "get_secrets_manager", lambda _ctx: SimpleNamespace(mask_values=lambda text: text)
    )

    agent = object.__new__(Agent)
    agent.context = SimpleNamespace(log=SimpleNamespace(set_progress=lambda *_a, **_k: None))
    agent.data = {}
    agent._system_prompt_cache = ["Rules"]
    agent.history = SimpleNamespace(output=lambda: [], all_messages=lambda: [])
    agent.read_prompt = lambda *_a, **_k: ""
    agent.get_system_prompt = lambda *_a, **_k: ["Rules"]
    loop = LoopData()
    loop.history_output = []
    loop.params_temporary = {}
    agent.loop_data = loop

    import agent as agent_module

    async def no_extensions(*_args, **_kwargs):
        return None

    monkeypatch.setattr(agent_module.extension, "call_extensions_async", no_extensions)
    prompt = await Agent.prepare_prompt.__wrapped__(agent, loop_data=loop)
    assert "responses_history" in loop.params_temporary

    model = LiteLLMChatWrapper(
        model="test", provider="openai", model_config=None, a0_api_mode="responses"
    )
    prepared = history_prepare(agent, {"model": model, "messages": prompt})
    assert prepared["responses_history_context"]["prompt"]


def history_prepare(agent, call):
    from helpers import responses_history as module

    return module.prepare_call(agent, call)

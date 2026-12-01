"""Reasoning stream must stay live without re-rendering the whole text per token."""
from types import SimpleNamespace

import pytest

import agent as agent_module
from agent import Agent
from helpers import extension
from helpers.llm_result import LLMResult


async def _run(monkeypatch, reasoning_chunks, clock, advance=0.0):
    agent = object.__new__(Agent)
    agent.context = SimpleNamespace(streaming_agent=None, task=None, log=SimpleNamespace(log=lambda **k: SimpleNamespace(id="x", update=lambda **kw: None)))
    agent.last_user_message = None
    agent.agent_name = "A0"
    events = []
    hooks = 0

    async def call_extensions(name, _agent=None, **kwargs):
        events.append(("extension", name))
        if name == "reasoning_stream_chunk":
            sd = kwargs["stream_data"]
            sd["full"] = "masked:" + sd["full"]

    async def call_model(*, reasoning_callback, response_callback, **_kwargs):
        nonlocal hooks
        full = ""
        for chunk in reasoning_chunks:
            hooks += 1
            clock.now += advance
            full += chunk
            await reasoning_callback(chunk, full)
        return LLMResult(response="done", reasoning=full)

    async def handle_reasoning(full):
        events.append(("handle_reasoning", full))

    async def no_response_stream(full):
        return None

    async def done(_result):
        return "done"

    async def no_intervention(*_args):
        return None

    async def no_prompt(**_kwargs):
        return []

    monkeypatch.setattr(extension, "call_extensions_async", call_extensions)
    monkeypatch.setattr(agent_module.time, "monotonic", lambda: clock.now)
    agent.prepare_prompt = no_prompt
    agent.handle_intervention = no_intervention
    agent.call_chat_model_turn = call_model
    agent.handle_reasoning_stream = handle_reasoning
    agent.handle_response_stream = no_response_stream
    agent.hist_add_ai_response = lambda *_a, **_k: SimpleNamespace(id="")
    agent._remember_llm_result_state = lambda *_a: None
    agent.process_llm_result_tools = done

    result = await Agent.monologue.__wrapped__(agent)
    return result, events, hooks


@pytest.mark.asyncio
async def test_reasoning_updates_are_bounded_and_flush_the_final_text(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    chunks = ["r" * 10] * 400  # 4000 chars streamed as small fragments
    result, events, hooks = await _run(monkeypatch, chunks, clock)

    handled = [value for kind, value in events if kind == "handle_reasoning"]
    sizes = [len(value) for value in handled]

    assert result == "done"
    assert hooks == 400
    # Every fragment still passes the masking extension.
    assert events.count(("extension", "reasoning_stream_chunk")) == 400
    # Contract: no per-token cadence — at most one update per char step
    # (or the time step), whichever the constants currently say.
    total_chars = sum(len(chunk) for chunk in chunks)
    bound = total_chars // agent_module._RESPONSE_STREAM_UPDATE_CHARS + 2
    assert 1 < len(handled) <= bound
    assert sizes == sorted(sizes)
    assert handled[-1] == "masked:" + "r" * 4000
    assert events.index(("handle_reasoning", handled[-1])) < events.index(
        ("extension", "reasoning_stream_end")
    )


@pytest.mark.asyncio
async def test_reasoning_time_bound_keeps_slow_tokens_live(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    _, events, _ = await _run(monkeypatch, ["t" * 10] * 3, clock, advance=0.03)

    handled = [value for kind, value in events if kind == "handle_reasoning"]
    assert len(handled) >= 1
    assert handled[-1] == "masked:" + "t" * 30

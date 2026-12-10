"""`filter_tool_prompts` is memoised per agent, policy and doc texts.

It runs once per prompt build over ~71 static tool docs and cost 19-36 ms; the
output is a pure function of the policy and the doc texts, so every turn paid it
again for an identical result.

Each test pins one way the key could be too coarse and serve a wrong filter.
"""

from __future__ import annotations

import pytest

from helpers import tool_policy


class _Ctx:
    def __init__(self, ctxid="ctx", project=""):
        self.id = ctxid
        self.data = {"project": project}

    def get_data(self, key, recursive=True):
        return self.data.get(key)


class _Cfg:
    profile = "default"


class _Agent:
    def __init__(self, ctxid="ctx", number=0, project=""):
        self.context = _Ctx(ctxid, project)
        self.number = number
        self.config = _Cfg()
        self.data = {}

    def get_data(self, key, recursive=True):
        return self.data.get(key)


PROMPTS = [("agent.system.tool.alpha.md", "alpha tool " * 10),
           ("agent.system.tool.beta.md", "beta tool " * 10)]


@pytest.fixture(autouse=True)
def _clear():
    tool_policy._FILTER_CACHE.clear()
    yield
    tool_policy._FILTER_CACHE.clear()


def _count_computes(monkeypatch):
    calls = []

    def counting(agent, prompts, policy, **kwargs):
        calls.append(1)
        return [f"filtered:{p}" for _f, p in prompts]

    monkeypatch.setattr(tool_policy, "_filter_tool_prompts_uncached", counting)
    return calls


def test_identical_inputs_compute_once(monkeypatch):
    calls = _count_computes(monkeypatch)
    agent = _Agent()
    policy = {"mode": "custom", "blocked": []}
    first = tool_policy.filter_tool_prompts(agent, PROMPTS, _policy=policy)
    second = tool_policy.filter_tool_prompts(agent, PROMPTS, _policy=policy)
    assert len(calls) == 1
    assert first == second
    # A caller mutating the returned list must not poison the cache.
    second.append("MUTATED")
    assert "MUTATED" not in tool_policy.filter_tool_prompts(agent, PROMPTS, _policy=policy)


def test_policy_change_recomputes(monkeypatch):
    calls = _count_computes(monkeypatch)
    agent = _Agent()
    tool_policy.filter_tool_prompts(agent, PROMPTS, _policy={"mode": "custom", "blocked": []})
    tool_policy.filter_tool_prompts(agent, PROMPTS, _policy={"mode": "custom", "blocked": ["alpha"]})
    assert len(calls) == 2, "a policy edit was served from the cache"


def test_doc_text_change_recomputes(monkeypatch):
    calls = _count_computes(monkeypatch)
    agent = _Agent()
    policy = {"mode": "custom", "blocked": []}
    tool_policy.filter_tool_prompts(agent, PROMPTS, _policy=policy)
    edited = [(PROMPTS[0][0], PROMPTS[0][1] + " changed"), PROMPTS[1]]
    tool_policy.filter_tool_prompts(agent, edited, _policy=policy)
    assert len(calls) == 2, "an edited tool doc was served from the cache"


def test_agents_do_not_share_filters(monkeypatch):
    calls = _count_computes(monkeypatch)
    policy = {"mode": "custom", "blocked": []}
    tool_policy.filter_tool_prompts(_Agent("ctx-a"), PROMPTS, _policy=policy)
    tool_policy.filter_tool_prompts(_Agent("ctx-b"), PROMPTS, _policy=policy)
    assert len(calls) == 2, "two agents shared one filter result"


def test_non_custom_mode_never_caches(monkeypatch):
    calls = _count_computes(monkeypatch)
    agent = _Agent()
    out = tool_policy.filter_tool_prompts(agent, PROMPTS, _policy={"mode": "all"})
    assert out == [p for _f, p in PROMPTS]
    assert not tool_policy._FILTER_CACHE
    assert not calls

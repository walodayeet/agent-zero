from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest

from plugins._model_config.helpers import model_config
from agent import Agent, AgentConfig, AgentContext


def test_utility_purpose_fallback_to_default_when_unconfigured(monkeypatch):
    """When a purpose is not configured in roles or utility_models, fall back to utility default."""
    preset = {
        "name": "DefaultPreset",
        "chat": {"provider": "mock", "name": "chat-model"},
        "utility": {"provider": "mock", "name": "default-utility"},
    }
    monkeypatch.setattr(model_config, "get_effective_preset_name", lambda _agent=None: "DefaultPreset")
    monkeypatch.setattr(model_config, "resolve_preset", lambda _name: preset)
    monkeypatch.setattr(
        model_config,
        "get_effective_config",
        lambda _agent=None: {"utility_model": {"provider": "mock", "name": "default-utility"}},
    )

    # Empty / None purpose
    cfg_none = model_config.get_utility_model_config(purpose=None)
    assert cfg_none["name"] == "default-utility"

    # Unknown / unconfigured purpose
    cfg_unknown = model_config.get_utility_model_config(purpose="unknown_purpose_xyz")
    assert cfg_unknown["name"] == "default-utility"


def test_utility_purpose_routes_via_roles(monkeypatch):
    """Preset roles mapping can specify purpose-specific model configurations."""
    preset = {
        "name": "CustomRoles",
        "chat": {"name": "chat"},
        "utility": {"name": "default-utility"},
        "roles": {
            "naming": {"provider": "mock", "name": "fast-naming-model"},
            "utility:compaction": {"provider": "mock", "name": "big-compactor-model"},
        },
    }
    monkeypatch.setattr(model_config, "get_effective_preset_name", lambda _agent=None: "CustomRoles")
    monkeypatch.setattr(model_config, "resolve_preset", lambda _name: preset)
    monkeypatch.setattr(
        model_config,
        "get_effective_config",
        lambda _agent=None: {"utility_model": {"name": "default-utility"}},
    )

    naming_cfg = model_config.get_utility_model_config(purpose="naming")
    assert naming_cfg["name"] == "fast-naming-model"

    compaction_cfg = model_config.get_utility_model_config(purpose="compaction")
    assert compaction_cfg["name"] == "big-compactor-model"

    unconfigured_cfg = model_config.get_utility_model_config(purpose="judge")
    assert unconfigured_cfg["name"] == "default-utility"


def test_utility_purpose_routes_via_utility_models_section(monkeypatch):
    """Presets and effective config support scoped utility_models section."""
    preset = {
        "name": "ScopedPreset",
        "utility": {"name": "default-utility"},
        "utility_models": {
            "judge": {"provider": "mock", "name": "precise-judge-model"},
            "turn_digest": "FastPreset",
        },
    }
    fast_preset = {
        "name": "FastPreset",
        "utility": {"provider": "mock", "name": "fast-digest-model"},
    }

    def mock_resolve(name):
        if name == "ScopedPreset":
            return preset
        if name == "FastPreset":
            return fast_preset
        return None

    monkeypatch.setattr(model_config, "get_effective_preset_name", lambda _agent=None: "ScopedPreset")
    monkeypatch.setattr(model_config, "resolve_preset", mock_resolve)
    monkeypatch.setattr(
        model_config,
        "get_effective_config",
        lambda _agent=None: {
            "utility_model": {"name": "default-utility"},
            "utility_models": preset["utility_models"],
        },
    )

    judge_cfg = model_config.get_utility_model_config(purpose="judge")
    assert judge_cfg["name"] == "precise-judge-model"

    digest_cfg = model_config.get_utility_model_config(purpose="turn_digest")
    assert digest_cfg["name"] == "fast-digest-model"


def test_build_utility_model_builds_configured_model(monkeypatch):
    """build_utility_model forwards purpose and builds proper ModelConfig."""
    created_models = []

    def mock_get_chat_model(provider, name, model_config=None, **kwargs):
        inst = SimpleNamespace(provider=provider, name=name, model_config=model_config, kwargs=kwargs)
        created_models.append(inst)
        return inst

    monkeypatch.setattr("models.get_chat_model", mock_get_chat_model)
    monkeypatch.setattr(
        model_config,
        "get_utility_model_config",
        lambda agent=None, purpose=None: {
            "provider": "mock",
            "name": f"model-for-{purpose or 'default'}",
            "ctx_length": 64000,
        },
    )

    m1 = model_config.build_utility_model(purpose="naming")
    assert m1.name == "model-for-naming"
    assert m1.model_config.ctx_length == 64000

    m2 = model_config.build_utility_model()
    assert m2.name == "model-for-default"


@pytest.mark.asyncio
async def test_call_utility_model_passes_purpose_to_extensions(isolated_chat_storage, monkeypatch):
    """Agent.call_utility_model forwards purpose into util_model_call_before/after."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    captured_call_data = []

    async def mock_call_extensions_async(point: str, agent=None, **kwargs):
        if point in ("util_model_call_before", "util_model_call_after"):
            captured_call_data.append((point, dict(kwargs.get("call_data", {}))))

    mock_model = MagicMock()
    mock_model.unified_call = AsyncMock(return_value=("mock response", "reasoning"))

    monkeypatch.setattr(
        "helpers.extension.call_extensions_async", mock_call_extensions_async
    )
    monkeypatch.setattr(agent, "get_utility_model", lambda purpose=None: mock_model)

    response = await agent.call_utility_model(
        system="sys",
        message="msg",
        purpose="custom_purpose",
    )

    assert response == "mock response"
    assert len(captured_call_data) == 2
    assert captured_call_data[0][0] == "util_model_call_before"
    assert captured_call_data[0][1]["purpose"] == "custom_purpose"
    assert captured_call_data[1][0] == "util_model_call_after"
    assert captured_call_data[1][1]["purpose"] == "custom_purpose"


@pytest.mark.asyncio
async def test_call_utility_model_legacy_signature_compatible(isolated_chat_storage, monkeypatch):
    """Agent.call_utility_model preserves compatibility with overridden get_utility_model() taking no args."""
    context = AgentContext(AgentConfig(mcp_servers=""))
    agent = Agent(0, AgentConfig(mcp_servers=""), context)

    mock_model = MagicMock()
    mock_model.unified_call = AsyncMock(return_value=("legacy response", ""))

    # Override get_utility_model with old signature: no purpose parameter
    def legacy_get_utility_model():
        return mock_model

    monkeypatch.setattr(agent, "get_utility_model", legacy_get_utility_model)

    # Calling with purpose should not crash on TypeError when delegate doesn't take purpose
    res = await agent.call_utility_model(system="s", message="m", purpose="naming")
    assert res == "legacy response"

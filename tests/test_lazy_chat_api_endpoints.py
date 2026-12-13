"""Tests verifying endpoints properly hydrate lazy chats on disk using AgentContext.use().

Verifies:
1. api/chat_create.py hydrates current_context so project/model overrides are inherited.
2. api/message_queue_add.py, send, and remove hydrate lazy chats instead of returning 404.
3. api/agent_profile_set.py hydrates lazy chats instead of returning 404.
4. helpers/mcp_server.py hydrates lazy chats instead of returning "Chat not found".
"""

import pytest
from unittest.mock import MagicMock
from agent import AgentContext


@pytest.mark.asyncio
async def test_chat_create_inherits_project_from_lazy_chat(monkeypatch):
    from api.chat_create import CreateChat
    import threading

    lazy_id = "lazy_parent_12345"
    mock_lazy = MagicMock()
    mock_lazy.id = lazy_id
    mock_lazy.get_data.side_effect = lambda k: "my_project" if k == "project" else None
    mock_lazy.get_output_data.return_value = {"name": "my_project", "title": "My Project"}

    # AgentContext.get returns None (lazy chat on disk)
    monkeypatch.setattr(AgentContext, "get", lambda cid: None)
    new_mock = MagicMock()
    new_mock.id = "new_child_6789"
    monkeypatch.setattr(AgentContext, "use", lambda cid: mock_lazy if cid == lazy_id else new_mock)

    handler = CreateChat(MagicMock(), threading.Lock())
    # Mock settings to enable inheritance
    from helpers import settings, projects
    monkeypatch.setattr(settings, "get_settings", lambda: {"chat_inherit_project": True})
    monkeypatch.setattr(projects, "reconcile_agent_profile", lambda ctx, name: None)

    res = await handler.process({"current_context": lazy_id, "new_context": "new_child_6789"}, MagicMock())
    assert res["ctxid"] == "new_child_6789"


@pytest.mark.asyncio
async def test_message_queue_add_hydrates_lazy_chat(monkeypatch):
    from api.message_queue_add import MessageQueueAdd
    from helpers import message_queue as mq
    import threading

    lazy_id = "lazy_queue_ctx_555"
    mock_ctx = MagicMock()
    mock_ctx.id = lazy_id

    monkeypatch.setattr(AgentContext, "get", lambda cid: None)
    monkeypatch.setattr(AgentContext, "use", lambda cid: mock_ctx if cid == lazy_id else None)
    monkeypatch.setattr(mq, "add", lambda ctx, text, atts, item_id: {"id": "item-1"})
    monkeypatch.setattr(mq, "get_queue", lambda ctx: [{"id": "item-1"}])

    handler = MessageQueueAdd(MagicMock(), threading.Lock())
    res = await handler.process({"context": lazy_id, "text": "hello"}, MagicMock())
    assert res["ok"] is True
    assert res["item_id"] == "item-1"


@pytest.mark.asyncio
async def test_agent_profile_set_hydrates_lazy_chat(monkeypatch):
    from api.agent_profile_set import SetAgentProfile
    from helpers import subagents, persist_chat
    import threading

    lazy_id = "lazy_profile_ctx_777"
    mock_ctx = MagicMock()
    mock_ctx.id = lazy_id
    mock_ctx.agent0 = MagicMock()

    monkeypatch.setattr(AgentContext, "get", lambda cid: None)
    monkeypatch.setattr(AgentContext, "use", lambda cid: mock_ctx if cid == lazy_id else None)
    monkeypatch.setattr(subagents, "get_available_agents_dict", lambda proj: {"default": MagicMock(title="Default")})
    from api import agent_profile_set
    monkeypatch.setattr(agent_profile_set, "save_tmp_chat", lambda ctx: None)
    monkeypatch.setattr(agent_profile_set, "initialize_agent", lambda **kw: MagicMock())
    monkeypatch.setattr(agent_profile_set, "mark_dirty_for_context", lambda *a, **kw: None)

    handler = SetAgentProfile(MagicMock(), threading.Lock())
    res = await handler.process({"context_id": lazy_id, "agent_profile": "default"}, MagicMock())
    assert res["ok"] is True
    assert res["agent_profile"] == "default"


@pytest.mark.asyncio
async def test_mcp_server_finish_chat_hydrates_lazy_chat(monkeypatch, tmp_path):
    from helpers import mcp_server, persist_chat, extension
    from initialize import initialize_agent
    lazy_id = "lazy_mcp_ctx_999"
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *args, **kwargs: None)
    monkeypatch.setattr(persist_chat, "CHATS_FOLDER", str(tmp_path / "chats"))
    monkeypatch.setattr(persist_chat, "_chat_index_path", lambda: str(tmp_path / "index.json"))
    monkeypatch.setattr(persist_chat, "_purge_lcm_session", lambda _id: None)
    monkeypatch.setattr(persist_chat, "_delete_provider_response_ids", lambda _ids: None)
    original = AgentContext(config=initialize_agent(), id=lazy_id)
    persist_chat.save_tmp_chat(original)
    AgentContext.remove(lazy_id)

    res = await mcp_server.finish_chat(chat_id=lazy_id)
    assert res.response == "Chat finished"
    assert res.chat_id == lazy_id
    assert AgentContext.get(lazy_id) is None
    assert not persist_chat.chat_file_exists(lazy_id)


def test_parallel_tools_get_job_hydrates_lazy_chat(monkeypatch):
    from helpers import parallel_tools
    lazy_id = "lazy_pt_ctx_888"
    mock_ctx = MagicMock()
    mock_ctx.id = lazy_id

    monkeypatch.setattr(AgentContext, "get", lambda cid: None)
    monkeypatch.setattr(AgentContext, "use", lambda cid: mock_ctx if cid == lazy_id else None)

    calls = []
    monkeypatch.setattr(parallel_tools, "_jobs_for_context", lambda ctx: calls.append(ctx) or {})
    res = parallel_tools._get_job(parent_context_id=lazy_id, job_id="job-123")
    assert res is None
    assert len(calls) == 1
    assert calls[0] is mock_ctx


@pytest.mark.asyncio
async def test_chat_name_hydrates_lazy_chat(monkeypatch):
    from plugins._chat_naming.api.chat_name import ChatName
    import threading
    lazy_id = "lazy_name_ctx_111"
    mock_ctx = MagicMock()
    mock_ctx.id = lazy_id
    mock_ctx.name = "Original Name"

    monkeypatch.setattr(AgentContext, "get", lambda cid: None)
    monkeypatch.setattr(AgentContext, "use", lambda cid: mock_ctx if cid == lazy_id else None)

    handler = ChatName(MagicMock(), threading.Lock())
    res = await handler.process({"kind": "chat", "action": "get", "item_id": lazy_id}, MagicMock())
    assert isinstance(res, dict)
    assert res["ok"] is True
    assert res["name"] == "Original Name"


@pytest.mark.asyncio
async def test_compact_chat_hydrates_lazy_chat(monkeypatch):
    from plugins._chat_compaction.api.compact_chat import CompactChat
    from plugins._chat_compaction.api import compact_chat
    import threading
    lazy_id = "lazy_compact_ctx_222"
    mock_ctx = MagicMock()
    mock_ctx.id = lazy_id
    mock_ctx.is_running.return_value = False
    mock_ctx.log.logs = [1, 2, 3]

    monkeypatch.setattr(AgentContext, "get", lambda cid: None)
    monkeypatch.setattr(AgentContext, "use", lambda cid: mock_ctx if cid == lazy_id else None)
    async def mock_stats(ctx):
        return {"token_count": 5000}
    monkeypatch.setattr(compact_chat, "get_compaction_stats", mock_stats)

    handler = CompactChat(MagicMock(), threading.Lock())
    res = await handler.process({"context": lazy_id, "action": "stats"}, MagicMock())
    assert isinstance(res, dict)
    assert res["ok"] is True
    assert res["stats"]["token_count"] == 5000


@pytest.mark.asyncio
async def test_model_override_hydrates_lazy_chat(monkeypatch):
    from plugins._model_config.api.model_override import ModelOverride
    from plugins._model_config.helpers import model_config
    import threading
    lazy_id = "lazy_override_ctx_333"
    mock_ctx = MagicMock()
    mock_ctx.id = lazy_id
    mock_ctx.get_data.return_value = {"preset": "gpt-4"}

    monkeypatch.setattr(AgentContext, "get", lambda cid: None)
    monkeypatch.setattr(AgentContext, "use", lambda cid: mock_ctx if cid == lazy_id else None)
    monkeypatch.setattr(model_config, "is_chat_override_allowed", lambda agent: True)
    monkeypatch.setattr(model_config, "get_configured_preset_name", lambda agent=None: "gpt-4")
    monkeypatch.setattr(model_config, "get_effective_preset_name", lambda agent=None: "gpt-4")

    handler = ModelOverride(MagicMock(), threading.Lock())
    res = await handler.process({"context_id": lazy_id, "action": "get"}, MagicMock())
    assert isinstance(res, dict)
    assert res["override"] == {"preset": "gpt-4"}


@pytest.mark.asyncio
async def test_composer_controls_hydrates_lazy_chat(monkeypatch):
    from plugins._a0_connector.api.v1.composer_controls import ComposerControls
    from helpers import extension
    import threading
    lazy_id = "lazy_composer_ctx_444"
    mock_ctx = MagicMock()
    mock_ctx.id = lazy_id

    monkeypatch.setattr(AgentContext, "get", lambda cid: None)
    monkeypatch.setattr(AgentContext, "use", lambda cid: mock_ctx if cid == lazy_id else None)
    async def mock_call_ext(name, **kwargs):
        kwargs["controls"].append({"id": "ctrl-1"})
    monkeypatch.setattr(extension, "call_extensions_async", mock_call_ext)

    handler = ComposerControls(MagicMock(), threading.Lock())
    res = await handler.process({"context_id": lazy_id, "action": "list"}, MagicMock())
    assert isinstance(res, dict)
    assert res["ok"] is True
    assert res["controls"] == [{"id": "ctrl-1"}]


def test_connector_commands_chat_hydrates_lazy_chat(monkeypatch):
    from plugins._commands.commands import connector_commands
    lazy_id = "lazy_cmd_ctx_555"
    mock_ctx = MagicMock()
    mock_ctx.id = lazy_id

    monkeypatch.setattr(AgentContext, "get", lambda cid: None)
    monkeypatch.setattr(AgentContext, "use", lambda cid: mock_ctx if cid == lazy_id else None)

    res = connector_commands._handle_chat({"positional": [lazy_id]})
    assert isinstance(res, dict)
    assert res["effects"][1]["type"] == "select_chat"
    assert res["effects"][1]["context_id"] == lazy_id

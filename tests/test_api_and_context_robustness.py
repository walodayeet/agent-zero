"""Regression tests for API input validation and context isolation.

Tests:
1. helpers/api.py input_data is always a dict even if request.get_json() returns None or non-dict.
2. Endpoints (chat_export, chat_files_path_get, nudge, pause, chat_reset, ctx_window_get, history_get)
   do not create ghost AgentContext instances when queried with non-existent context IDs.
3. helpers/projects.py activate_project and deactivate_project hydrate lazy contexts.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from helpers.api import ApiHandler
from agent import AgentContext


class DummyHandler(ApiHandler):
    async def process(self, input_data, request):
        # Must be able to call .get without AttributeError
        return {"got": input_data.get("key", "default")}


@pytest.mark.asyncio
async def test_api_handler_guards_null_and_non_dict_json():
    import threading
    handler = DummyHandler(app=MagicMock(), thread_lock=threading.Lock())

    # Mock request where is_json is True and get_json returns None
    req_null = MagicMock()
    req_null.is_json = True
    req_null.data = b"null"
    req_null.get_json.return_value = None

    resp = await handler.handle_request(req_null)
    assert resp.status_code == 200
    assert b'"default"' in resp.data

    # Mock request where get_json returns a list
    req_list = MagicMock()
    req_list.is_json = True
    req_list.data = b"[1, 2, 3]"
    req_list.get_json.return_value = [1, 2, 3]

    resp_list = await handler.handle_request(req_list)
    assert resp_list.status_code == 200
    assert b'"default"' in resp_list.data


@pytest.mark.asyncio
async def test_query_endpoints_do_not_create_ghost_contexts():
    from api.ctx_window_get import GetCtxWindow
    from api.history_get import GetHistory
    from api.chat_export import ExportChat
    from api.chat_files_path_get import GetChatFilesPath
    from api.nudge import Nudge
    from api.pause import Pause
    from api.chat_reset import Reset

    fake_id = "ghost_test_99999"

    # Ensure fake_id does not exist before
    assert AgentContext.get(fake_id) is None

    import threading
    lock = threading.Lock()
    app = MagicMock()

    # GetCtxWindow
    h_win = GetCtxWindow(app, lock)
    res_win = await h_win.process({"context": fake_id}, MagicMock())
    assert res_win == {"content": "", "tokens": 0}
    assert AgentContext.get(fake_id) is None

    # GetHistory
    h_hist = GetHistory(app, lock)
    res_hist = await h_hist.process({"context": fake_id}, MagicMock())
    assert res_hist == {"history": "", "tokens": 0}
    assert AgentContext.get(fake_id) is None

    # ExportChat should raise Exception
    h_exp = ExportChat(app, lock)
    with pytest.raises(Exception, match=f"Context {fake_id} not found"):
        await h_exp.process({"ctxid": fake_id}, MagicMock())
    assert AgentContext.get(fake_id) is None

    # GetChatFilesPath should raise Exception
    h_path = GetChatFilesPath(app, lock)
    with pytest.raises(Exception, match=f"Context {fake_id} not found"):
        await h_path.process({"ctxid": fake_id}, MagicMock())
    assert AgentContext.get(fake_id) is None

    # Nudge should raise Exception
    h_nudge = Nudge(app, lock)
    with pytest.raises(Exception, match=f"Context {fake_id} not found"):
        await h_nudge.process({"ctxid": fake_id}, MagicMock())
    assert AgentContext.get(fake_id) is None

    # Pause should raise Exception
    h_pause = Pause(app, lock)
    with pytest.raises(Exception, match=f"Context {fake_id} not found"):
        await h_pause.process({"context": fake_id}, MagicMock())
    assert AgentContext.get(fake_id) is None

    # Reset should raise Exception
    h_reset = Reset(app, lock)
    with pytest.raises(Exception, match=f"Context {fake_id} not found"):
        await h_reset.process({"context": fake_id}, MagicMock())
    assert AgentContext.get(fake_id) is None


@pytest.mark.asyncio
async def test_activate_project_hydrates_lazy_context(monkeypatch):
    from helpers import projects, persist_chat
    from agent import AgentContext

    fake_lazy_id = "lazy_ctx_test_8888"
    mock_context = MagicMock()
    mock_context.id = fake_lazy_id

    # Mock load_edit_project_data
    monkeypatch.setattr(projects, "load_edit_project_data", lambda name: {"title": "Test Title", "color": "#fff"})
    # AgentContext.get returns None (not in memory)
    monkeypatch.setattr(AgentContext, "get", lambda cid: None)
    # AgentContext.use hydrates it from disk
    monkeypatch.setattr(AgentContext, "use", lambda cid: mock_context if cid == fake_lazy_id else None)
    monkeypatch.setattr(projects, "reconcile_agent_profile", lambda ctx, name: None)
    monkeypatch.setattr(persist_chat, "save_tmp_chat", lambda ctx: None)

    # Calling activate_project should hydrate and succeed
    projects.activate_project(fake_lazy_id, "my_project", mark_dirty=False)
    mock_context.set_data.assert_called_with(projects.CONTEXT_DATA_KEY_PROJECT, "my_project")

    # Calling deactivate_project should hydrate and succeed
    projects.deactivate_project(fake_lazy_id, mark_dirty=False)
    mock_context.set_data.assert_called_with(projects.CONTEXT_DATA_KEY_PROJECT, None)


@pytest.mark.asyncio
async def test_chat_remove_validates_context_id():
    import threading
    from api.chat_remove import RemoveChat
    h = RemoveChat(MagicMock(), threading.Lock())
    res = await h.process({"context": ""}, MagicMock())
    assert getattr(res, "status_code", None) == 400

    res_spaces = await h.process({"context": "   "}, MagicMock())
    assert getattr(res_spaces, "status_code", None) == 400


@pytest.mark.asyncio
async def test_chat_load_validates_chats_list():
    import threading
    from api.chat_load import LoadChats
    h = LoadChats(MagicMock(), threading.Lock())
    res = await h.process({"chats": []}, MagicMock())
    assert getattr(res, "status_code", None) == 400

    res_invalid = await h.process({"chats": "not_a_list"}, MagicMock())
    assert getattr(res_invalid, "status_code", None) == 400


@pytest.mark.asyncio
async def test_delete_work_dir_file_guards_empty_and_root():
    import threading
    from api.delete_work_dir_file import DeleteWorkDirFile
    h = DeleteWorkDirFile(MagicMock(), threading.Lock())
    res_empty = await h.process({"path": ""}, MagicMock())
    assert res_empty.get("error") == "Path is required"

    res_root = await h.process({"path": "/"}, MagicMock())
    assert res_root.get("error") == "Path is required"


@pytest.mark.asyncio
async def test_download_work_dir_file_validates_path():
    import threading
    from api.download_work_dir_file import DownloadFile
    h = DownloadFile(MagicMock(), threading.Lock())
    req = MagicMock()
    req.args = {}
    res = await h.process({"path": ""}, req)
    assert getattr(res, "status_code", None) == 400


@pytest.mark.asyncio
async def test_image_get_validates_path():
    import threading
    from api.image_get import ImageGet
    h = ImageGet(MagicMock(), threading.Lock())
    req = MagicMock()
    req.args = {}
    res = await h.process({"path": ""}, req)
    assert getattr(res, "status_code", None) == 400


@pytest.mark.asyncio
async def test_api_log_get_safely_coerces_length(monkeypatch):
    import threading
    from api.api_log_get import ApiLogGet
    mock_ctx = MagicMock()
    mock_ctx.id = "ctx_log_test"
    mock_ctx.log.logs = [1, 2, 3]
    mock_ctx.log.guid = "guid-1"
    mock_ctx.log.progress = ""
    mock_ctx.log.progress_active = False
    mock_ctx.log.output.return_value = MagicMock(items=["a", "b"])

    monkeypatch.setattr(AgentContext, "use", lambda cid: mock_ctx if cid == "ctx_log_test" else None)

    h = ApiLogGet(MagicMock(), threading.Lock())
    req = MagicMock()
    req.method = "POST"
    # Pass length as string "2"
    res = await h.process({"context_id": "ctx_log_test", "length": "2"}, req)
    assert isinstance(res, dict)
    assert res["log"]["total_items"] == 3

    # Pass invalid non-numeric string length
    res2 = await h.process({"context_id": "ctx_log_test", "length": "invalid"}, req)
    assert isinstance(res2, dict)
    assert res2["log"]["total_items"] == 3


@pytest.mark.asyncio
async def test_settings_set_guards_non_dict_payload():
    import threading
    from api.settings_set import SetSettings
    h = SetSettings(MagicMock(), threading.Lock())
    res = await h.process({"settings": "invalid_string"}, MagicMock())
    assert getattr(res, "status_code", None) == 400


@pytest.mark.asyncio
async def test_upload_endpoints_return_400_on_missing_files():
    import threading
    from api.upload import UploadFile
    from api.upload_work_dir_files import UploadWorkDirFiles

    h_up = UploadFile(MagicMock(), threading.Lock())
    class _EmptyFiles(dict):
        def getlist(self, key):
            return []

    req_empty = MagicMock()
    req_empty.files = _EmptyFiles()
    req_empty.form = {}
    res_up = await h_up.process({}, req_empty)
    assert getattr(res_up, "status_code", None) == 400

    h_workdir = UploadWorkDirFiles(MagicMock(), threading.Lock())
    res_workdir = await h_workdir.process({}, req_empty)
    assert getattr(res_workdir, "status_code", None) == 400


@pytest.mark.asyncio
async def test_message_api_rejects_empty_text_without_attachments(monkeypatch):
    """An empty /api/message used to run a real turn on an empty user message."""
    import api.message as message_module

    handler = message_module.Message.__new__(message_module.Message)
    request = MagicMock()
    request.content_type = "application/json"
    request.get_json.return_value = {"text": "   ", "context": "ctx-empty"}

    context = MagicMock(id="ctx-empty")
    monkeypatch.setitem(AgentContext._contexts, context.id, context)

    with patch.object(message_module.Message, "use_context", return_value=context), patch(
        "helpers.task_runtime.resume_wakes"
    ), patch("helpers.extension.call_extensions_async", new_callable=AsyncMock):
        response = await handler.process({}, request)

    assert response.status_code == 400
    context.communicate_human.assert_not_called()


@pytest.mark.asyncio
async def test_message_api_allows_attachments_only(monkeypatch):
    import api.message as message_module

    handler = message_module.Message.__new__(message_module.Message)
    request = MagicMock()
    request.content_type = "application/json"
    request.get_json.return_value = {"text": "", "context": "ctx-file"}

    context = MagicMock(id="ctx-file")
    monkeypatch.setitem(AgentContext._contexts, context.id, context)

    async def _hook(_point, *, agent=None, data=None):
        data["attachment_paths"] = ["/a0/usr/uploads/pic.png"]

    task = MagicMock()
    task.result = AsyncMock(return_value="accepted")
    context.communicate_human.return_value = task
    with patch.object(message_module.Message, "use_context", return_value=context), patch(
        "helpers.task_runtime.resume_wakes"
    ), patch("helpers.extension.call_extensions_async", side_effect=_hook), patch.object(
        message_module.mq, "log_user_message"
    ):
        response = await handler.process({}, request)

    context.communicate_human.assert_called_once()
    message = context.communicate_human.call_args.args[0]
    assert message.message == ""
    assert message.attachments == ["/a0/usr/uploads/pic.png"]
    assert response == {"message": "accepted", "context": "ctx-file"}
    task.result.assert_awaited_once()

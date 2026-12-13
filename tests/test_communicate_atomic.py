"""Two concurrent sends must start one turn; the second becomes an intervention."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from agent import AgentContext, UserMessage, InterventionException
from initialize import initialize_agent


class _Task:
    def __init__(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def kill(self):
        self.alive = False

    def add_done_callback(self, callback):
        self.callback = callback


def test_second_message_intervenes_instead_of_starting_a_turn():
    ctx = AgentContext(config=initialize_agent(), id="atomic-comm", set_current=False)
    AgentContext._contexts[ctx.id] = ctx
    try:
        started = []
        task = _Task()
        ctx.run_task = lambda *a, **k: (started.append(1), task)[1]

        first = ctx.communicate(UserMessage("one"))
        second = ctx.communicate(UserMessage("two"))

        assert len(started) == 1, "the second message must not start another turn"
        assert first is second is task
        assert ctx.get_agent().intervention.message == "two"
        ctx.paused = True
        assert ctx.communicate(UserMessage("background"), only_if_idle=True) is None
        assert ctx.get_agent().intervention.message == "two"
        assert ctx.paused is True
        assert len(started) == 1
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.parametrize("busy,hook", [
    (False, "communicate/start"),
    (True, "communicate/start"),
    (True, "communicate/end"),
    (False, "get_agent/start"),
])
def test_admission_hooks_do_not_block_other_chats(monkeypatch, busy, hook):
    from helpers import extension

    config = initialize_agent()
    blocked = AgentContext(config=config, id="admission-hook-blocked")
    other = AgentContext(config=config, id="admission-hook-other")
    first = _Task()
    other_task = _Task()
    blocked.run_task = lambda *args: first
    other.run_task = lambda *args: other_task
    if busy:
        assert blocked.communicate_human(UserMessage("initial")) is first

    entered = threading.Event()
    release = threading.Event()

    class BlockingHook(extension.Extension):
        def execute(self, data, **kwargs):
            if data["args"][0] is blocked:
                if hook == "communicate/start":
                    data["args"] = (blocked, UserMessage("rewritten", id="hook-id"))
                elif hook == "communicate/end":
                    assert data["result"] is first
                entered.set()
                assert release.wait(5), "test did not release the blocked hook"

    resolve = extension._get_extension_classes

    def extensions(point, **kwargs):
        if point == f"_functions/agent/AgentContext/{hook}":
            return [BlockingHook]
        return resolve(point, **kwargs)

    monkeypatch.setattr(extension, "_get_extension_classes", extensions)
    try:
        with ThreadPoolExecutor(2) as pool:
            waiting = pool.submit(blocked.communicate_human, UserMessage("waiting"))
            try:
                assert entered.wait(2), "human admission did not call the hook"
                independent = pool.submit(other.communicate_human, UserMessage("independent"))
                assert independent.result(2) is other_task
            finally:
                release.set()
            assert waiting.result(2) is first
            if busy and hook == "communicate/start":
                assert [(m.id, m.message) for m in blocked._human_pending] == [("hook-id", "rewritten")]
    finally:
        AgentContext.remove(blocked.id)
        AgentContext.remove(other.id)


@pytest.mark.asyncio
async def test_human_batch_preserves_ids_attachments_and_one_interruption(monkeypatch):
    from helpers import extension, history
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    ctx = AgentContext(config=initialize_agent(), id="human-batch", set_current=False)
    task = _Task()
    ctx.task = task
    ctx._turn_token = object()
    ctx._human_owned_task = task
    ctx._turn_state = "active"
    ctx.agent0.loop_data = SimpleNamespace(current_tool=None)
    try:
        ctx.communicate_human(UserMessage("first", ["/first"], id="1"))
        ctx.communicate_human(UserMessage("second", ["/second"], id="2"))
        with pytest.raises(InterventionException):
            await ctx.agent0.handle_intervention()
        rows = ctx.agent0.history.output()
        assert [row["id"] for row in rows] == ["1", "2"]
        assert "/first" in str(history.output_langchain(rows))
        assert "/second" in str(history.output_langchain(rows))
        await ctx.agent0.handle_intervention()
        assert len(ctx.agent0.history.output()) == 2
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
async def test_late_batch_stays_in_same_task_and_stop_prevents_followup(monkeypatch):
    from helpers import extension
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    async def extensions(*a, **k):
        pass
    monkeypatch.setattr(extension, "call_extensions_async", extensions)
    ctx = AgentContext(config=initialize_agent(), id="human-late", set_current=False)
    ctx.task = _Task()
    ctx._human_owned_task = ctx.task
    token = ctx._turn_token = object()
    ctx._turn_state = "active"
    calls = []
    async def chain(agent, message):
        ctx.communicate_human(UserMessage("one", id="1"))
        ctx.communicate_human(UserMessage("two", id="2"))
        return "first response"
    async def monologue():
        calls.append([row["id"] for row in ctx.agent0.history.output()])
        return "second response"
    ctx._process_chain = chain
    ctx.agent0.monologue = monologue
    try:
        assert await ctx._process_human_chain(ctx.agent0, UserMessage("initial"), token) == "second response"
        assert calls == [["1", "2"]]
        assert ctx._turn_state == "sealed"
        ctx._turn_token = token
        ctx._turn_state = "active"
        async def stopped_chain(agent, message):
            ctx.communicate_human(UserMessage("discarded", id="stop"))
            ctx.kill_process()
            return "stopped"
        ctx._process_chain = stopped_chain
        assert await ctx._process_human_chain(ctx.agent0, UserMessage("initial"), token) == "stopped"
        assert calls == [["1", "2"]]
        assert ctx._human_pending == []
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
async def test_external_task_keeps_existing_steering(monkeypatch):
    from helpers import extension
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    ctx = AgentContext(config=initialize_agent(), id="human-external", set_current=False)
    external = _Task()
    ctx.task = external
    try:
        message = UserMessage("steer", id="external")
        assert ctx.communicate_human(message) is external
        assert ctx.agent0.intervention is message
        assert ctx._human_pending == []
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
async def test_failed_turn_delivers_already_accepted_followup(monkeypatch):
    from helpers import extension
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    async def no_extensions(*args, **kwargs):
        pass
    monkeypatch.setattr(extension, "call_extensions_async", no_extensions)
    ctx = AgentContext(config=initialize_agent(), id="human-failed", set_current=False)
    ctx.task = _Task()
    ctx._human_owned_task = ctx.task
    token = ctx._turn_token = object()
    ctx._turn_state = "active"
    async def chain(agent, message):
        ctx.communicate_human(UserMessage("followup", id="followup"))
        raise RuntimeError("first turn failed")
    async def monologue():
        assert ctx.agent0.history.output()[-1]["id"] == "followup"
        return "followup response"
    ctx._process_chain = chain
    ctx.agent0.monologue = monologue
    try:
        assert await ctx._process_human_chain(ctx.agent0, UserMessage("initial"), token) == "followup response"
        assert not ctx._human_pending
    finally:
        AgentContext.remove(ctx.id)


def test_stale_completion_does_not_end_replacement_turn(monkeypatch):
    from helpers import extension
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    ctx = AgentContext(config=initialize_agent(), id="stale-human-turn", set_current=False)
    tasks = []
    def start(*args):
        task = _Task()
        tasks.append(task)
        return task
    ctx.run_task = start
    try:
        ctx.communicate_human(UserMessage("first"))
        old = tasks[0]
        ctx._turn_state = "sealed"
        ctx.communicate_human(UserMessage("second"))
        current_token = ctx._turn_token
        old.callback(None)
        assert ctx.task is tasks[1]
        assert ctx._turn_token is current_token
        assert ctx._turn_state == "pending"
    finally:
        AgentContext.remove(ctx.id)


def test_completed_lifecycle_between_receipt_check_and_commit_rejects_message(monkeypatch):
    from helpers import extension, persist_chat
    from helpers.message_admission import MessageAdmission

    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    ctx = AgentContext(config=initialize_agent(), id="admission-lifecycle-race", set_current=False)
    receipt = MessageAdmission(ctx, ctx.log.guid, None)
    row = ctx.log.log(type="user", content="waiting", id="waiting")
    original_get_agent = ctx.get_agent
    started = []

    def cross_lifecycle():
        lifecycle = persist_chat.begin_lifecycle(ctx.id, ctx)
        persist_chat.end_lifecycle(lifecycle)
        return original_get_agent()

    monkeypatch.setattr(ctx, "get_agent", cross_lifecycle)
    monkeypatch.setattr(ctx, "run_task", lambda *a, **k: started.append(True) or _Task())
    try:
        with pytest.raises(RuntimeError, match="Chat changed before message admission"):
            receipt.dispatch(UserMessage("waiting", id="waiting"), row, ctx.communicate_human)
        assert not started
        assert not receipt.committed
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.parametrize("send_all", [False, True])
def test_rejected_queued_message_survives_completed_lifecycle(monkeypatch, send_all):
    from helpers import extension, message_queue, persist_chat

    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    ctx = AgentContext(config=initialize_agent(), id="queue-lifecycle-race", set_current=False)
    message_queue.add(ctx, "waiting", item_id="waiting")
    original_get_agent = ctx.get_agent

    def cross_lifecycle():
        lifecycle = persist_chat.begin_lifecycle(ctx.id, ctx)
        persist_chat.end_lifecycle(lifecycle)
        return original_get_agent()

    monkeypatch.setattr(ctx, "get_agent", cross_lifecycle)
    try:
        with pytest.raises(RuntimeError, match="Chat changed before message admission"):
            if send_all:
                message_queue.send_all_aggregated(ctx)
            else:
                message_queue.send_selected(ctx)
        assert [item["id"] for item in message_queue.get_queue(ctx)] == ["waiting"]
        assert ctx.task is None
    finally:
        AgentContext.remove(ctx.id)


def test_new_human_turn_does_not_reuse_completed_task(monkeypatch):
    from helpers import extension
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    ctx = AgentContext(config=initialize_agent(), id="human-future", set_current=False)
    old = _Task()
    old.alive = False
    ctx.task = old
    created = []
    def start(fn, agent, message):
        if ctx.task is None:
            ctx.task = _Task()
        created.append(ctx.task)
        return ctx.task
    ctx.run_task = start
    try:
        assert ctx.communicate_human(UserMessage("next")) is created[0]
        assert created[0] is not old
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["connector", "web"])
async def test_humans_wait_for_external_compaction_and_receive_answer(monkeypatch, surface):
    from helpers import extension, history
    from plugins._a0_connector.api.v1 import compact_chat as connector
    from plugins._chat_compaction.api import compact_chat as web
    from plugins._chat_compaction.helpers import compactor

    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    async def no_extensions(*a, **k):
        pass
    monkeypatch.setattr(extension, "call_extensions_async", no_extensions)
    monkeypatch.setattr(compactor, "_build_model", lambda *a: ({"ctx_length": 128000}, object()))
    monkeypatch.setattr(compactor, "_save_pre_compaction_backup", lambda *a: {"txt": "/synthetic/backup"})
    monkeypatch.setattr(compactor, "save_tmp_chat", lambda *a: None)
    async def stats(ctx):
        return {"token_count": compactor.MIN_COMPACTION_TOKENS}
    monkeypatch.setattr(compactor, "get_compaction_stats", stats)
    monkeypatch.setattr(web, "get_compaction_stats", stats)
    entered, release = threading.Event(), threading.Event()
    async def summarize(*a):
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        return "synthetic summary"
    monkeypatch.setattr(compactor, "_compact_single_pass", summarize)
    ctx = AgentContext(config=initialize_agent(), id="human-compact", set_current=False)
    async def monologue():
        return "human answer"
    monkeypatch.setattr(ctx.agent0, "monologue", monologue)
    monkeypatch.setattr(connector.connector_context, "resolve_context", lambda _: ctx)
    monkeypatch.setattr(AgentContext, "use", staticmethod(lambda _: ctx))
    ctx.agent0.hist_add_user_message(UserMessage("old", id="old"))
    ctx.log.log(type="user", heading="one")
    ctx.log.log(type="response", heading="two")
    try:
        handler = connector.CompactChat if surface == "connector" else web.CompactChat
        assert (await handler(None, threading.Lock()).process({"context": ctx.id}, None))["ok"]
        assert await asyncio.to_thread(entered.wait, 5)
        external = ctx.task
        first = ctx.communicate_human(UserMessage("one", ["/synthetic/one"], id="one"))
        second = ctx.communicate_human(UserMessage("two", ["/synthetic/two"], id="two"))
        assert first is second and first is not external
        release.set()
        assert await asyncio.gather(first.result(timeout=5), second.result(timeout=5)) == ["human answer", "human answer"]
        rows = ctx.agent0.history.output()
        assert [row.get("id") for row in rows][-2:] == ["one", "two"]
        rendered = str(history.output_langchain(rows))
        assert "/synthetic/one" in rendered and "/synthetic/two" in rendered
    finally:
        release.set()
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["connector", "web"])
@pytest.mark.parametrize("complete", [False, True])
async def test_compaction_launch_rejects_lifecycle_change(monkeypatch, surface, complete):
    from helpers import extension, persist_chat
    from plugins._a0_connector.api.v1 import compact_chat as connector
    from plugins._chat_compaction.api import compact_chat as web
    from plugins._chat_compaction.helpers import compactor

    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    ctx = AgentContext(config=initialize_agent(), id="compact-lifecycle", set_current=False)
    ctx.log.log(type="user", heading="one")
    ctx.log.log(type="response", heading="two")
    monkeypatch.setattr(connector.connector_context, "resolve_context", lambda _: ctx)
    monkeypatch.setattr(AgentContext, "use", staticmethod(lambda _: ctx))
    lifecycle = None
    async def stats(context):
        nonlocal lifecycle
        lifecycle = persist_chat.begin_lifecycle(context.id, context)
        if complete:
            persist_chat.end_lifecycle(lifecycle)
            lifecycle = None
        return {"token_count": compactor.MIN_COMPACTION_TOKENS}
    monkeypatch.setattr(compactor, "get_compaction_stats", stats)
    monkeypatch.setattr(web, "get_compaction_stats", stats)
    try:
        handler = connector.CompactChat if surface == "connector" else web.CompactChat
        response = await handler(None, threading.Lock()).process({"context": ctx.id}, None)
        assert response.status_code == 409
        assert not ctx.is_running()
    finally:
        if lifecycle:
            persist_chat.end_lifecycle(lifecycle)
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stop", "reset"])
async def test_stop_or_reset_cancels_compaction_and_waiting_human(monkeypatch, action):
    from helpers import extension
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    ctx = AgentContext(config=initialize_agent(), id="compact-cancel", set_current=False)
    entered, canceled = threading.Event(), threading.Event()
    async def compaction():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            canceled.set()
    try:
        task = ctx.run_task(compaction, _non_consuming=True)
        assert await asyncio.to_thread(entered.wait, 5)
        human = ctx.communicate_human(UserMessage("waiting", id="waiting"))
        getattr(ctx, "kill_process" if action == "stop" else "reset")()
        assert await asyncio.to_thread(canceled.wait, 5)
        assert not human.is_alive() and not task.is_alive()
        assert ctx._human_pending == []
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
async def test_canceled_compaction_still_delivers_waiting_human(monkeypatch):
    from helpers import extension
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    async def no_extensions(*a, **k):
        pass
    monkeypatch.setattr(extension, "call_extensions_async", no_extensions)
    ctx = AgentContext(config=initialize_agent(), id="compact-canceled", set_current=False)
    entered = threading.Event()
    async def compaction():
        entered.set()
        await asyncio.Event().wait()
    async def monologue():
        return "answer after cancellation"
    monkeypatch.setattr(ctx.agent0, "monologue", monologue)
    try:
        predecessor = ctx.run_task(compaction, _non_consuming=True)
        assert await asyncio.to_thread(entered.wait, 5)
        human = ctx.communicate_human(UserMessage("waiting", id="waiting"))
        predecessor.kill()
        assert await human.result(timeout=5) == "answer after cancellation"
        assert ctx.agent0.history.output()[-1]["id"] == "waiting"
    finally:
        AgentContext.remove(ctx.id)


@pytest.mark.asyncio
async def test_failed_compaction_still_delivers_waiting_human(monkeypatch):
    from helpers import extension
    monkeypatch.setattr(extension, "call_extensions_sync", lambda *a, **k: None)
    async def no_extensions(*a, **k):
        pass
    monkeypatch.setattr(extension, "call_extensions_async", no_extensions)
    ctx = AgentContext(config=initialize_agent(), id="compact-failure", set_current=False)
    entered, release = threading.Event(), threading.Event()
    async def compaction():
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        raise ValueError("compaction failed")
    async def monologue():
        return "answer after failure"
    monkeypatch.setattr(ctx.agent0, "monologue", monologue)
    try:
        ctx.run_task(compaction, _non_consuming=True)
        assert await asyncio.to_thread(entered.wait, 5)
        human = ctx.communicate_human(UserMessage("waiting", id="waiting"))
        release.set()
        assert await human.result(timeout=5) == "answer after failure"
        assert ctx.agent0.history.output()[-1]["id"] == "waiting"
    finally:
        release.set()
        AgentContext.remove(ctx.id)


def test_human_admission_rejected_during_lifecycle_operation():
    from helpers import persist_chat
    ctx = AgentContext(config=initialize_agent(), id="human-lifecycle", set_current=False)
    lifecycle = persist_chat.begin_lifecycle(ctx.id, ctx)
    try:
        with pytest.raises(RuntimeError, match="Chat changed before message admission"):
            ctx.communicate_human(UserMessage("during reset"))
        assert not ctx.is_running()
    finally:
        persist_chat.end_lifecycle(lifecycle)
        AgentContext.remove(ctx.id)


def test_idle_only_message_can_start_turn():
    ctx = AgentContext(config=initialize_agent(), id="idle-atomic-comm", set_current=False)
    try:
        task = _Task()
        scheduled = []
        ctx.run_task = lambda _fn, _agent, message: (scheduled.append(message), task)[1]
        ctx.paused = True
        assert ctx.communicate(UserMessage("background"), only_if_idle=True) is task
        assert [msg.message for msg in scheduled] == ["background"]
        assert ctx.get_agent().intervention is None
        assert ctx.paused is False
    finally:
        AgentContext.remove(ctx.id)

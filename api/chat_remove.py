from helpers.api import ApiHandler, Input, Output, Request, Response
from agent import AgentContext
from helpers import persist_chat
from helpers.task_scheduler import TaskScheduler


class RemoveChat(ApiHandler):
    async def process(self, input: Input, request: Request) -> Output:
        ctxid = str(input.get("context", "") or "").strip()
        if not ctxid:
            return Response("Missing context id", status=400)

        context = AgentContext.use(ctxid)
        return await self.delete_context(ctxid, context)

    async def delete_context(self, ctxid, context, *, lifecycle=None):
        own = lifecycle is None
        if own:
            try:
                lifecycle = persist_chat.begin_lifecycle(ctxid, context)
            except persist_chat.LifecycleConflict:
                return Response("Context changed during deletion", status=409)
        try:
            scheduler = TaskScheduler.get()
            task_ids = [task.uuid for task in scheduler.get_tasks_by_context_id(ctxid)]
            scheduler.cancel_tasks_by_context(ctxid, terminate_thread=True)
            if not persist_chat.delete_chat(ctxid, context, reset=True, lifecycle=lifecycle):
                return Response("Context changed during deletion", status=409)
            await scheduler.reload()
            for task_id in task_ids:
                await scheduler.remove_task_by_uuid(task_id)
            from helpers.state_monitor_integration import mark_dirty_all
            mark_dirty_all(reason="api.chat_remove.RemoveChat")
            return {"message": "Context removed."}
        finally:
            if own:
                persist_chat.end_lifecycle(lifecycle)

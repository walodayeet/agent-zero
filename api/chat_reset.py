from helpers.api import ApiHandler, Input, Output, Request, Response


from helpers import message_queue, persist_chat
from helpers.task_scheduler import TaskScheduler


class Reset(ApiHandler):
    async def process(self, input: Input, request: Request) -> Output:
        ctxid = input.get("context", "")

        if not ctxid:
            raise Exception("No context id provided")
        context = self.use_context(ctxid, create_if_not_exists=False)
        try:
            lifecycle = persist_chat.begin_lifecycle(ctxid, context)
        except persist_chat.LifecycleConflict:
            return Response("Context changed during reset", status=409)
        try:
            TaskScheduler.get().cancel_tasks_by_context(ctxid, terminate_thread=True)
            context.reset()
            message_queue.remove(context)
            persist_chat.save_tmp_chat(context, lifecycle=lifecycle)
            persist_chat.remove_msg_files(ctxid)
        finally:
            persist_chat.end_lifecycle(lifecycle)

        # Reset updates context metadata (log guid/version) and must refresh other tabs' lists.
        from helpers.state_monitor_integration import mark_dirty_all
        mark_dirty_all(reason="api.chat_reset.Reset")

        return {
            "message": "Agent restarted.",
        }

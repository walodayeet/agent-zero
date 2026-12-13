from agent import AgentContext
from helpers.api import ApiHandler, Request, Response
from helpers import persist_chat
from helpers.persist_chat import delete_chat
from helpers.print_style import PrintStyle
import json


class ApiTerminateChat(ApiHandler):
    @classmethod
    def requires_auth(cls) -> bool:
        return False

    @classmethod
    def requires_csrf(cls) -> bool:
        return False

    @classmethod
    def requires_api_key(cls) -> bool:
        return True

    @classmethod
    def get_methods(cls) -> list[str]:
        return ["POST"]

    async def process(self, input: dict, request: Request) -> dict | Response:
        try:
            # Get context_id from input
            context_id = input.get("context_id")

            if not context_id:
                return Response(
                    '{"error": "context_id is required"}',
                    status=400,
                    mimetype="application/json"
                )

            # Check if context exists
            context = AgentContext.use(context_id)
            if context is None:
                return Response(
                    '{"error": "Chat context not found"}',
                    status=404,
                    mimetype="application/json"
                )

            try:
                lifecycle = persist_chat.begin_lifecycle(context.id, context)
            except persist_chat.LifecycleConflict:
                return Response('{"error": "Chat changed during deletion"}', status=409, mimetype="application/json")
            try:
                # Cancel any bound scheduler tasks
                from helpers.task_scheduler import TaskScheduler
                scheduler = TaskScheduler.get()
                task_ids = [task.uuid for task in scheduler.get_tasks_by_context_id(context.id)]
                scheduler.cancel_tasks_by_context(context.id, terminate_thread=True)

                # Stop processing and delete the expected chat context.
                if not delete_chat(context.id, context, reset=True, lifecycle=lifecycle):
                    return Response('{"error": "Chat changed during deletion"}', status=409, mimetype="application/json")

                await scheduler.reload()
                for task_id in task_ids:
                    await scheduler.remove_task_by_uuid(task_id)
            finally:
                persist_chat.end_lifecycle(lifecycle)

            from helpers.state_monitor_integration import mark_dirty_all
            mark_dirty_all(reason="api.api_terminate_chat.ApiTerminateChat")

            # Log the deletion
            PrintStyle(
                background_color="#E74C3C", font_color="white", bold=True, padding=True
            ).print(f"API Chat deleted: {context_id}")

            # Return success response
            return {
                "success": True,
                "message": "Chat deleted successfully",
                "context_id": context_id
            }

        except Exception as e:
            PrintStyle.error(f"API terminate chat error: {str(e)}")
            return Response(
                json.dumps({"error": f"Internal server error: {str(e)}"}),
                status=500,
                mimetype="application/json"
            )

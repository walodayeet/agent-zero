from agent import AgentContext
from helpers.api import ApiHandler, Request, Response
from helpers.persist_chat import remove_chat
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
            if not context:
                return Response(
                    '{"error": "Chat context not found"}',
                    status=404,
                    mimetype="application/json"
                )

            # Cancel any bound scheduler tasks
            from helpers.task_scheduler import TaskScheduler
            scheduler = TaskScheduler.get()
            scheduler.cancel_tasks_by_context(context.id, terminate_thread=True)

            # Stop processing and reset context
            context.reset()

            # Delete the chat context
            AgentContext.remove(context.id)
            remove_chat(context.id)

            await scheduler.reload()
            for task in scheduler.get_tasks_by_context_id(context.id):
                await scheduler.remove_task_by_uuid(task.uuid)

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

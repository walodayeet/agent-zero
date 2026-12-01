from helpers.api import ApiHandler
from flask import Request, Response
from agent import AgentContext


class NotificationsMarkRead(ApiHandler):
    @classmethod
    def requires_auth(cls) -> bool:
        return True

    async def process(self, input: dict, request: Request) -> dict | Response:
        notification_ids = input.get("notification_ids", [])
        # Coerce explicitly: a truthy STRING is the classic footgun, and
        # `{"mark_all": "false"}` marked every notification read.
        raw_mark_all = input.get("mark_all", False)
        if isinstance(raw_mark_all, str):
            mark_all = raw_mark_all.strip().lower() in {"1", "true", "yes", "on"}
        else:
            mark_all = bool(raw_mark_all)

        notification_manager = AgentContext.get_notification_manager()

        if mark_all:
            notification_manager.mark_all_read()
            return {"success": True, "message": "All notifications marked as read"}

        # Accept a single string id as a convenience: callers commonly pass
        # `notification_ids: "xyz"` instead of `["xyz"]`, and returning 400 for that
        # was unnecessary friction.
        if isinstance(notification_ids, str) and notification_ids.strip():
            notification_ids = [notification_ids.strip()]

        if not notification_ids:
            return {"success": False, "error": "No notification IDs provided"}

        if not isinstance(notification_ids, list):
            return {"success": False, "error": "notification_ids must be a list"}

        # Mark specific notifications as read
        marked_count = notification_manager.mark_read_by_ids(notification_ids)

        return {
            "success": True,
            "marked_count": marked_count,
            "message": f"Marked {marked_count} notifications as read"
        }

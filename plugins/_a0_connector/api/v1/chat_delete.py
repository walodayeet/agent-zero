"""POST /api/plugins/_a0_connector/v1/chat_delete."""
from __future__ import annotations
import plugins._a0_connector.helpers.chat_context as connector_context

from helpers.api import Request, Response
import plugins._a0_connector.api.v1.base as connector_base
from plugins._a0_connector.helpers.ws_runtime import abort_transfers_for_context


class ChatDelete(connector_base.ProtectedConnectorApiHandler):
    async def process(self, input: dict, request: Request) -> dict | Response:
        from agent import AgentContext
        from api.chat_remove import RemoveChat

        context_id = connector_context.extract_context_id(input)
        if not context_id:
            return Response(
                response='{"error": "context_id is required"}',
                status=400,
                mimetype="application/json",
            )

        context = connector_context.resolve_context(context_id)
        if context is None:
            return Response(
                response='{"error": "Context not found"}',
                status=404,
                mimetype="application/json",
            )

        from helpers import persist_chat
        try:
            lifecycle = persist_chat.begin_lifecycle(context_id, context)
        except persist_chat.LifecycleConflict:
            return Response("Context changed during deletion", status=409)
        try:
            try:
                await abort_transfers_for_context(
                    context_id,
                    reason="chat deleted during transfer",
                )
                handler = RemoveChat(self.app, self.thread_lock)
                result = await handler.delete_context(context_id, context, lifecycle=lifecycle)
                if isinstance(result, Response):
                    return result
            finally:
                persist_chat.end_lifecycle(lifecycle)
        except Exception as exc:
            return Response(
                response=f'{{"error": "{str(exc)}"}}',
                status=500,
                mimetype="application/json",
            )

        return {"context_id": context_id, "status": "deleted"}

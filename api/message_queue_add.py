from helpers.api import ApiHandler, Request, Response
from helpers import message_queue as mq
from agent import AgentContext
from helpers.state_monitor_integration import mark_dirty_for_context


class MessageQueueAdd(ApiHandler):
    """Add a message to the queue."""

    async def process(self, input: dict, request: Request) -> dict | Response:
        ctxid = input.get("context", "")
        context = AgentContext.use(ctxid) if ctxid else None
        if not context:
            return Response("Context not found", status=404)

        text = input.get("text", "")
        # `{"text": null}` raised AttributeError on .strip() -> 500; a str
        # `attachments` was iterated character by character into bogus paths.
        text = text.strip() if isinstance(text, str) else ""
        attachments = input.get("attachments", [])  # filenames from /upload API
        if isinstance(attachments, str):
            attachments = [attachments]
        elif not isinstance(attachments, list):
            attachments = []
        attachments = [a for a in attachments if isinstance(a, str) and a.strip()]
        item_id = input.get("item_id")

        if not text and not attachments:
            return Response("Empty message", status=400)

        item = mq.add(context, text, attachments, item_id)
        mark_dirty_for_context(context.id, reason="message_queue_add")
        return {"ok": True, "item_id": item["id"], "queue_length": len(mq.get_queue(context))}

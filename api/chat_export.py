from helpers.api import ApiHandler, Input, Output, Request, Response

from helpers import persist_chat

class ExportChat(ApiHandler):
    async def process(self, input: Input, request: Request) -> Output:
        ctxid = input.get("ctxid") or input.get("context_id") or input.get("context") or ""
        if not ctxid:
            raise Exception("No context id provided")

        context = self.use_context(ctxid, create_if_not_exists=False)
        content = persist_chat.export_json_chat(context)
        return {
            "message": "Chats exported.",
            "ctxid": context.id,
            "content": content,
        }
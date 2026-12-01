from helpers.api import ApiHandler, Request, Response

class Nudge(ApiHandler):
    async def process(self, input: dict, request: Request) -> dict | Response:
        ctxid = input.get("ctxid") or input.get("context_id") or input.get("context") or ""
        if not ctxid:
            raise Exception("No context id provided")

        context = self.use_context(ctxid, create_if_not_exists=False)
        context.nudge()

        msg = "Process reset, agent nudged."
        context.log.log(type="info", content=msg)
        
        return {
            "message": msg,
            "ctxid": context.id,
        }
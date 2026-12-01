from helpers.api import ApiHandler, Request, Response


class GetHistory(ApiHandler):
    async def process(self, input: dict, request: Request) -> dict | Response:
        ctxid = input.get("context", "")
        if not ctxid:
            return {"history": "", "tokens": 0}
        try:
            context = self.use_context(ctxid, create_if_not_exists=False)
        except Exception:
            return {"history": "", "tokens": 0}
        agent = context.streaming_agent or context.agent0
        history = agent.history.output_text()
        size = agent.history.get_tokens()

        return {
            "history": history,
            "tokens": size
        }
import asyncio

from helpers.extension import Extension
from helpers.print_style import PrintStyle
from helpers import errors

from helpers.errors import HandledException


class HandleCriticalException(Extension):
    async def execute(self, data: dict = {}, **kwargs):
        if not self.agent:
            return

        if not (exception:= data.get("exception")):
            return

        # when exception is HandledException, keep it active, no logging here
        if isinstance(exception, HandledException):
            return 

        # asyncio cancel - chat is being terminated, print out and re-raise as handledException
        if isinstance(exception, asyncio.CancelledError):
            PrintStyle(font_color="white", background_color="red", padding=True).print(
                f"Context {self.agent.context.id} terminated during message loop"
            )
            data["exception"] = HandledException(exception)
            return

        # other exceptions should be logged and re-raised as HandledException
        error_text = errors.error_text(exception)
        error_message = errors.format_error(exception)

        PrintStyle(font_color="red", padding=True).print(error_message)
        # A failed turn must stay legible after the chat cools down: give the row
        # a stable heading and a bounded body instead of an unlabelled blob that
        # gets buried under later "Superseded" steps.
        summary = error_text.strip().splitlines()[0][:300] if error_text.strip() else str(exception)
        self.agent.context.log.log(
            type="error",
            heading=f"{self.agent.agent_name}: Turn failed — {summary}",
            content=error_message[:4000],
        )
        PrintStyle(font_color="red", padding=True).print(
            f"{self.agent.agent_name}: {error_text}"
        )

        data["exception"] = HandledException(exception)

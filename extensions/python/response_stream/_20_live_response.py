from helpers import persist_chat, tokens
from helpers import extract_tools
from helpers.extension import Extension
from agent import LoopData
import asyncio
from helpers.log import LogItem
from helpers import log


class LiveResponse(Extension):

    async def execute(
        self,
        loop_data: LoopData = LoopData(),
        text: str = "",
        parsed: dict = {},
        **kwargs,
    ):
        if not self.agent:
            return
            
        try:
            tool_name, tool_args = extract_tools.normalize_tool_request(parsed)
            message = tool_args.get("text")
            if not isinstance(message, str) or not message.strip():
                message = tool_args.get("message")
            if (
                tool_name != "response"
                or not isinstance(message, str)
                or not message.strip()
            ):
                return  # not a response

            # One bubble per turn: the handle lives in params_persistent, which
            # survives model iterations (params_temporary does not).
            from agent import get_response_item, set_response_item

            log_item = get_response_item(loop_data)
            if log_item is None:
                # Share id with the agent log item so branching covers the response bubble
                gen_item = loop_data.params_temporary.get("log_item_generating")
                shared_id = gen_item.id if gen_item and gen_item.id else ""
                log_item = self.agent.context.log.log(
                    type="response",
                    heading=f"icon://chat {self.agent.agent_name}: Responding",
                    id=shared_id,
                )
                set_response_item(loop_data, log_item)

            # update log message; `finished: False` lets the client stream plain
            # text and run the markdown pass only once, at the end.
            log_item.update(content=message, kvps={**(log_item.kvps or {}), "finished": False})
        except Exception as e:
            pass

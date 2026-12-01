from helpers.api import ApiHandler, Request, Response

from helpers.state_snapshot import build_snapshot


class Poll(ApiHandler):

    async def process(self, input: dict, request: Request) -> dict | Response:
        return await build_snapshot(
            context=input.get("context"),
            log_from=input.get("log_from", 0),
            notifications_from=input.get("notifications_from", 0),
            timezone=input.get("timezone"),
            log_limit=input.get("log_limit", 0),
            log_page_from=input.get("log_page_from", -1),
            # Only a real boolean opts out; a mobile/CLI client sending "1"/garbage
            # must keep receiving collections.
            include_collections=input.get("collections_delta") is not True,
        )

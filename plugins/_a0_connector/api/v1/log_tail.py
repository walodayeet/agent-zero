"""POST /api/plugins/_a0_connector/v1/log_tail."""
from __future__ import annotations

from helpers.api import Request, Response
import plugins._a0_connector.api.v1.base as connector_base
import plugins._a0_connector.helpers.chat_context as connector_context


class LogTail(connector_base.ProtectedConnectorApiHandler):
    async def process(self, input: dict, request: Request) -> dict | Response:
        from plugins._a0_connector.helpers.event_bridge import (
            get_context_log_entries,
            get_context_log_entry_count,
        )

        context_id = connector_context.extract_context_id(input)
        if not context_id:
            return Response(
                response='{"error": "context_id is required"}',
                status=400,
                mimetype="application/json",
            )

        try:
            after = max(int(input.get("after", 0) or 0), 0)
        except (TypeError, ValueError):
            after = 0

        try:
            limit = max(1, min(int(input.get("limit", 50) or 50), 250))
        except (TypeError, ValueError):
            limit = 50

        # Pass the limit into the reader so the returned cursor matches the page:
        # slicing after the fact left last_sequence at the log end, and a client
        # following it would skip every event past the first page.
        events, last_sequence = get_context_log_entries(context_id, after=after, limit=limit)
        limited_events = events[:limit]
        # The reader already caps at `limit`, so compare the cursor to the log end.
        total = get_context_log_entry_count(context_id)
        return {
            "context_id": context_id,
            "events": limited_events,
            "last_sequence": last_sequence,
            "has_more": last_sequence < total,
        }

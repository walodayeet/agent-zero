"""Context event streaming bridge for the a0-connector plugin."""
from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Callable

from helpers.print_style import PrintStyle


EVENT_USER_MESSAGE = "user_message"
EVENT_ASSISTANT_DELTA = "assistant_delta"
EVENT_ASSISTANT_MESSAGE = "assistant_message"
EVENT_TOOL_START = "tool_start"
EVENT_TOOL_OUTPUT = "tool_output"
EVENT_TOOL_END = "tool_end"
EVENT_CODE_START = "code_start"
EVENT_CODE_OUTPUT = "code_output"
EVENT_WARNING = "warning"
EVENT_ERROR = "error"
EVENT_INFO = "info"
EVENT_STATUS = "status"
EVENT_UTIL_MESSAGE = "util_message"
EVENT_MESSAGE_COMPLETE = "message_complete"
EVENT_CONTEXT_UPDATED = "context_updated"

_LOG_TYPE_MAP: dict[str, str] = {
    "a2a_chat": EVENT_TOOL_START,
    "agent": EVENT_STATUS,
    "ai_response": EVENT_ASSISTANT_MESSAGE,
    "behavior_adjustment": EVENT_TOOL_START,
    "browser": EVENT_TOOL_OUTPUT,
    "code": EVENT_CODE_START,
    "code_exe": EVENT_CODE_OUTPUT,
    "code_output": EVENT_CODE_OUTPUT,
    "computer_use_remote": EVENT_TOOL_START,
    "document_query": EVENT_TOOL_START,
    "error": EVENT_ERROR,
    "goal": EVENT_TOOL_START,
    "hint": EVENT_STATUS,
    "info": EVENT_INFO,
    "input": EVENT_USER_MESSAGE,
    "mcp": EVENT_TOOL_START,
    "memory": EVENT_TOOL_START,
    "notify_user": EVENT_TOOL_START,
    "progress": EVENT_STATUS,
    "response": EVENT_ASSISTANT_MESSAGE,
    "scheduler": EVENT_TOOL_START,
    "search_engine": EVENT_TOOL_START,
    "skills_tool": EVENT_TOOL_START,
    "subagent": EVENT_STATUS,
    "tool": EVENT_TOOL_START,
    "tool_output": EVENT_TOOL_OUTPUT,
    "user": EVENT_USER_MESSAGE,
    "util": EVENT_UTIL_MESSAGE,
    "vision_load": EVENT_TOOL_START,
    "wait": EVENT_STATUS,
    "warning": EVENT_WARNING,
}


def log_entry_to_connector_event(
    log_entry: dict[str, Any],
    context_id: str,
) -> dict[str, Any]:
    entry_type = str(log_entry.get("type", "")).strip()
    event_type = _LOG_TYPE_MAP.get(entry_type, EVENT_STATUS)
    item_no = int(log_entry.get("no", 0) or 0)

    data: dict[str, Any] = {}
    content = log_entry.get("content")
    heading = log_entry.get("heading")
    kvps = log_entry.get("kvps")

    if isinstance(content, str) and content:
        data["text"] = content
    if isinstance(heading, str) and heading:
        data["heading"] = heading
    if isinstance(kvps, dict) and kvps:
        data["meta"] = kvps

    return {
        "context_id": context_id,
        "sequence": item_no + 1,
        "event": event_type,
        "timestamp": log_entry.get("timestamp", ""),
        "data": data,
    }


def _resolve_context(context_id: str):
    """Hydrate a saved-but-unloaded chat so history/log reads are not empty."""
    from plugins._a0_connector.helpers.chat_context import resolve_context

    return resolve_context(context_id)


def _is_streaming_item(entry: dict[str, Any]) -> bool:
    """An item whose content is still growing (`kvps.finished is False`)."""
    kvps = entry.get("kvps")
    return isinstance(kvps, dict) and kvps.get("finished") is False


def get_context_log_entries(
    context_id: str,
    after: int = 0,
    limit: int | None = None,
    *,
    reemit_streaming: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Return connector events plus the next cursor, in ITEM space.

    ``sequence`` is ``item.no + 1``, so ``after`` must be item space too. This used
    to page `log.output()`, whose start/end index `log.updates`: updates outrun
    items under streaming (a 4-item chat had 12 updates), so a client resuming
    from the last sequence it saw re-read items and page sizes wobbled with
    stream churn. `Log.items()` is the item-space reader written for this.
    """
    try:
        context = _resolve_context(context_id)
        if context is None:
            return [], 0

        start = max(int(after or 0), 0)
        limit_n = int(limit or 0)
        log_output = (
            context.log.items(start, limit_n) if limit_n > 0 else context.log.items(start)
        )
        entries = [entry for entry in log_output.items if isinstance(entry, dict)]
        events = [log_entry_to_connector_event(entry, context_id) for entry in entries]

        if not reemit_streaming:
            return events, int(log_output.end)

        # Item space is append-only: an item is emitted once, when its `no` is new.
        # A streaming answer is ONE item whose content grows across many pushes, so
        # the cursor has already passed it and the client never sees an update --
        # the answer appears fully formed only when the turn ends. Re-emit the last
        # item while it is still unfinished so the client can append deltas.
        try:
            tail_output = context.log.items(max(0, int(context.log.item_count) - 1))
        except Exception:
            return events, int(log_output.end)
        tail = [entry for entry in tail_output.items if isinstance(entry, dict)]
        if not tail or not _is_streaming_item(tail[-1]):
            return events, int(log_output.end)

        streaming_entry = tail[-1]
        streaming_event = log_entry_to_connector_event(streaming_entry, context_id)
        if any(event["sequence"] == streaming_event["sequence"] for event in events):
            # Already in this page (the caller had not seen it yet); keep the
            # fresh copy and drop the stale duplicate.
            events = [
                event for event in events if event["sequence"] != streaming_event["sequence"]
            ]
        events.append(streaming_event)
        # Cursor stays at the item end: the streaming item is re-sent on the next
        # poll, and the client upserts by sequence instead of appending blindly.
        return events, max(int(log_output.end), int(streaming_event["sequence"]))
    except Exception as exc:
        PrintStyle.error(
            f"[a0-connector] event_bridge error for context {context_id}: {exc}"
        )
        return [], max(int(after or 0), 0)


def get_context_log_entry_count(context_id: str) -> int:
    """Item-space cursor for a context (matches `sequence`)."""
    try:
        context = _resolve_context(context_id)
        if context is None:
            return 0
        return int(context.log.item_count)
    except Exception as exc:
        PrintStyle.error(
            f"[a0-connector] event_bridge cursor error for context {context_id}: {exc}"
        )
        return 0


async def stream_context_events(
    context_id: str,
    from_sequence: int = 0,
    poll_interval: float = 0.5,
    timeout: float = 300.0,
    emit_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    cursor = max(int(from_sequence or 0), 0)
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        events, next_cursor = get_context_log_entries(context_id, after=cursor)
        for event in events:
            if emit_fn is not None:
                try:
                    result = emit_fn(event)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception as exc:
                    PrintStyle.error(f"[a0-connector] emit_fn error: {exc}")
            yield event

        cursor = max(cursor, next_cursor)
        await asyncio.sleep(poll_interval)

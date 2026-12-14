import logging

from agent import AgentContext
from helpers.api import ApiHandler, Request, Response

logger = logging.getLogger(__name__)


def _mark_stopped_turn(user_item, stopped_at: float) -> None:
    """Record the terminal stop on the stopped turn's own user row.

    `LogItem.update` carries the expected object and the item's guid, so a reset
    or a replacement row is a no-op instead of moving the marker into another
    turn. Idempotent: a second Stop overwrites the same field on the same row.
    """
    kvps = dict(getattr(user_item, "kvps", None) or {})
    kvps["turn_stopped_at"] = stopped_at
    user_item.update(kvps=kvps)


def _latest_user_log_item(log):
    """Newest user LogItem, or None when the log has no user rows."""
    try:
        items = list(getattr(log, "logs", []) or [])
    except Exception:
        return None
    for item in reversed(items):
        if str(getattr(item, "type", "")) == "user":
            return item
    return None


def stop_context(context: AgentContext) -> dict:
    import time

    was_running = context.is_running()
    turn_was_active = was_running or getattr(context, "_turn_state", None) in ("pending", "active")
    # Capture the stopped turn's anchor before the kill. A user message accepted
    # while the stop is in flight must not receive the marker; updating this
    # exact LogItem (expected object + guid) cannot touch a replacement turn.
    captured_user_item = _latest_user_log_item(context.log)

    from helpers import task_runtime

    # Stop must actually silence the turn: drop queued wakes and keep background
    # completions from starting an unprompted turn seconds later.
    task_runtime.clear_pending_wakes(context)
    task_runtime.suppress_wakes(context)
    try:
        task_runtime.cancel_context_tasks_sync(
            context, clear=False, reason="Stopped by the user."
        )
    except Exception:
        pass
    context.kill_process()
    context.paused = False
    context.log.set_progress("", active=False)

    message = "Agent process stopped."
    if turn_was_active:
        if captured_user_item is None:
            # Minimal log doubles / a context with no user row have nothing to
            # anchor the durable marker to; preserve the legacy visible row there
            # only. A real active turn always has its user row.
            try:
                context.log.log(type="info", content=message, finished=True)
            except Exception:
                logger.warning("failed to append the legacy stop marker row", exc_info=True)
        else:
            try:
                # Durable source-authoritative terminal state on the stopped
                # turn's own row. No extra row is appended: an append could land
                # inside a concurrently accepted new turn, and holding Log._lock
                # across Log.log would run mark_dirty/notification work under the
                # outer lock. LogItem.update carries expected object + guid, so a
                # reset is a no-op and a second Stop overwrites the same field.
                _mark_stopped_turn(captured_user_item, time.time())
            except Exception:
                logger.warning("failed to record stop marker on the user row", exc_info=True)
        try:
            from helpers import persist_chat

            persist_chat.save_tmp_chat(context)
        except Exception:
            logger.warning("failed to persist the durable stop marker", exc_info=True)

    return {
        "message": message,
        "context": context.id,
        "stopped": was_running,
    }


class Stop(ApiHandler):
    async def process(self, input: dict, request: Request) -> dict | Response:
        ctxid = input.get("context", "")
        if not isinstance(ctxid, str) or not ctxid.strip():
            return Response(
                '{"error": "context is required"}',
                status=400,
                mimetype="application/json",
            )

        context = AgentContext.use(ctxid.strip())
        if not context:
            return Response(
                '{"error": "Chat context not found"}',
                status=404,
                mimetype="application/json",
            )
        return stop_context(context)

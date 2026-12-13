from __future__ import annotations

import asyncio
import os
import types
from datetime import datetime
from typing import Any, Mapping, TypedDict, Union, get_args, get_origin, get_type_hints

from dataclasses import dataclass, replace

import pytz  # type: ignore[import-untyped]

from agent import AgentContext, AgentContextType

from helpers.dotenv import env_flag, get_dotenv_value
from helpers.localization import Localization
from helpers.strings import truncate_text_by_ratio
from helpers.task_scheduler import TaskScheduler


class SnapshotV1(TypedDict):
    deselect_chat: bool
    context: str
    contexts: list[dict[str, Any]] | None
    tasks: list[dict[str, Any]] | None
    logs: list[dict[str, Any]]
    log_guid: str
    log_version: int
    # Item-space offset of the first returned item; the client pages older rows
    # with it when the window does not start at 0.
    log_start: int
    # Historical behavior: when no context is selected, log_progress is 0 (falsy).
    # When a context is active, it is usually a string.
    log_progress: str | int
    log_progress_active: bool
    # Authoritative "a monologue is running" flag, sourced from task liveness.
    # `log_progress_active` is a DISPLAY field: every logged item re-arms it
    # (`log.py:354-359`), including the informational steps plugins emit from
    # their own `monologue_end` hook, so it stays True after a turn has ended.
    turn_active: bool
    paused: bool
    notifications: list[dict[str, Any]]
    notifications_guid: str
    notifications_version: int

@dataclass(frozen=True)
class StateRequestV1:
    context: str | None
    log_from: int
    notifications_from: int
    timezone: str
    collections_delta: bool = False
    log_limit: int = 0
    log_page_from: int = -1


class StateRequestValidationError(ValueError):
    def __init__(
        self,
        *,
        reason: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.details = details or {}


def _annotation_to_isinstance_types(annotation: Any) -> tuple[type, ...]:
    """Convert type annotation to tuple suitable for isinstance()."""
    origin = get_origin(annotation)

    # Handle Union (typing.Union or types.UnionType from X | Y)
    _union_type = getattr(types, "UnionType", None)
    if origin is Union or origin is _union_type:
        result: list[type] = []
        for arg in get_args(annotation):
            result.extend(_annotation_to_isinstance_types(arg))
        return tuple(result)

    # Generic aliases: list[X] -> list, dict[K,V] -> dict
    if origin is not None:
        return (origin,)

    if isinstance(annotation, type):
        return (annotation,)

    return ()


def _build_schema_from_typeddict(td: type) -> dict[str, tuple[type, ...]]:
    """Extract field names and isinstance-compatible types from TypedDict."""
    return {k: _annotation_to_isinstance_types(v) for k, v in get_type_hints(td).items()}


_SNAPSHOT_V1_SCHEMA = _build_schema_from_typeddict(SnapshotV1)
SNAPSHOT_SCHEMA_V1_KEYS: tuple[str, ...] = tuple(_SNAPSHOT_V1_SCHEMA.keys())


def validate_snapshot_schema_v1(snapshot: Mapping[str, Any]) -> None:
    if not isinstance(snapshot, dict):
        raise TypeError("snapshot must be a dict")
    expected = set(SNAPSHOT_SCHEMA_V1_KEYS)
    actual = set(snapshot.keys())
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing or extra:
        message = "snapshot schema mismatch"
        if missing:
            message += f"; missing={missing}"
        if extra:
            message += f"; unexpected={extra}"
        raise ValueError(message)

    for key, expected_types in _SNAPSHOT_V1_SCHEMA.items():
        if expected_types and not isinstance(snapshot.get(key), expected_types):
            type_desc = " | ".join(t.__name__ for t in expected_types)
            raise TypeError(f"snapshot.{key} must be {type_desc}")


def _coerce_non_negative_int(value: Any, default: int = 0) -> int:
    try:
        as_int = int(value)
    except (TypeError, ValueError):
        return default
    return as_int if as_int >= 0 else default


def _get_agent_profile_labels() -> dict[str, str]:
    try:
        from helpers import subagents

        return {
            str(item.get("key") or ""): str(item.get("label") or item.get("key") or "")
            for item in subagents.get_all_agents_list()
            if item.get("key")
        }
    except Exception:
        return {}


def _apply_agent_profile_metadata(
    context_data: dict[str, Any],
    ctx: AgentContext,
    labels: dict[str, str],
) -> None:
    agent_config = getattr(getattr(ctx, "agent0", None), "config", None)
    profile = str(
        getattr(agent_config, "profile", None)
        or getattr(getattr(ctx, "config", None), "profile", "")
        or ""
    )
    context_data["agent_profile"] = profile
    context_data["agent_profile_label"] = labels.get(profile, profile) if profile else ""


def _prune_missing_saved_contexts() -> None:
    from helpers import persist_chat

    saved_ids = persist_chat.saved_chat_ids()
    for ctx in AgentContext.all():
        if ctx.type == AgentContextType.BACKGROUND or ctx.is_running():
            continue
        if (
            ctx.data.get(persist_chat.SAVED_CHAT_CONTEXT_DATA_KEY)
            and ctx.id not in saved_ids
            # Re-check disk: saved_ids may be stale vs. a concurrent first save.
            and not persist_chat.chat_file_exists(ctx.id)
        ):
            AgentContext.remove(ctx.id)


def parse_state_request_payload(payload: Mapping[str, Any]) -> StateRequestV1:
    context = payload.get("context")
    log_from = payload.get("log_from")
    notifications_from = payload.get("notifications_from")
    timezone = payload.get("timezone")
    collections_delta = payload.get("collections_delta", False)

    if context is not None and not isinstance(context, str):
        raise StateRequestValidationError(
            reason="context_type",
            message="context must be a string or null",
            details={"context_type": type(context).__name__},
        )
    if not isinstance(log_from, int) or log_from < 0:
        raise StateRequestValidationError(
            reason="log_from",
            message="log_from must be an integer >= 0",
            details={"log_from": log_from},
        )
    if not isinstance(notifications_from, int) or notifications_from < 0:
        raise StateRequestValidationError(
            reason="notifications_from",
            message="notifications_from must be an integer >= 0",
            details={"notifications_from": notifications_from},
        )
    if not isinstance(timezone, str) or not timezone.strip():
        raise StateRequestValidationError(
            reason="timezone_empty",
            message="timezone must be a non-empty string",
            details={"timezone": timezone},
        )
    if not isinstance(collections_delta, bool):
        raise StateRequestValidationError(
            reason="collections_delta_type",
            message="collections_delta must be a boolean",
            details={"collections_delta_type": type(collections_delta).__name__},
        )

    tz = timezone.strip()
    try:
        pytz.timezone(tz)
    except pytz.exceptions.UnknownTimeZoneError as exc:
        raise StateRequestValidationError(
            reason="timezone_invalid",
            message="timezone must be a valid IANA timezone name",
            details={"timezone": tz},
        ) from exc

    ctxid: str | None = context.strip() if isinstance(context, str) else None
    if ctxid == "":
        ctxid = None
    return StateRequestV1(
        context=ctxid,
        log_from=log_from,
        notifications_from=notifications_from,
        timezone=tz,
        collections_delta=collections_delta,
        log_limit=_coerce_non_negative_int(payload.get("log_limit"), default=0),
        log_page_from=_coerce_non_negative_int(payload.get("log_page_from"), default=-1),
    )


def _coerce_state_request_inputs(
    *,
    context: Any,
    log_from: Any,
    notifications_from: Any,
    timezone: Any,
    log_limit: Any = 0,
    log_page_from: Any = -1,
) -> StateRequestV1:
    tz = timezone if isinstance(timezone, str) and timezone else None
    tz = tz or get_dotenv_value("DEFAULT_USER_TIMEZONE", Localization.get().get_timezone())

    ctxid: str | None = context.strip() if isinstance(context, str) else None
    if ctxid == "":
        ctxid = None

    return StateRequestV1(
        context=ctxid,
        log_from=_coerce_non_negative_int(log_from, default=0),
        notifications_from=_coerce_non_negative_int(notifications_from, default=0),
        timezone=tz,
        log_limit=_coerce_non_negative_int(log_limit, default=0),
        log_page_from=_coerce_non_negative_int(log_page_from, default=-1),
    )


def advance_state_request_after_snapshot(
    request: StateRequestV1,
    snapshot: Mapping[str, Any],
) -> StateRequestV1:
    log_from = request.log_from
    notifications_from = request.notifications_from

    try:
        log_from = int(snapshot.get("log_version", log_from))
    except (TypeError, ValueError):
        pass

    try:
        notifications_from = int(snapshot.get("notifications_version", notifications_from))
    except (TypeError, ValueError):
        pass

    return replace(
        request,
        log_from=log_from,
        notifications_from=notifications_from,
    )


def _instant_key(value: Any) -> float:
    """Sort key for mixed-offset `created_at` values.

    ``Context.output()`` serializes timestamps with the user's offset at creation
    time, so stored chats mix ``+00:00`` and ``+07:00``. Comparing the raw text
    sorts by wall clock; parse to the UTC instant instead.
    """
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _log_window_size() -> int:
    """Number of tail items a full (log_from == 0) snapshot returns."""
    default = 150
    return _coerce_non_negative_int(os.environ.get("A0_LOG_WINDOW", default), default=default)


def _log_live_items() -> int:
    """Newest items whose content stays verbatim in a serialized snapshot."""
    default = 40
    return _coerce_non_negative_int(os.environ.get("A0_LOG_LIVE_ITEMS", default), default=default)


def _log_old_chars() -> int:
    """Character cap applied to the content of older serialized items."""
    default = 8000
    return _coerce_non_negative_int(os.environ.get("A0_LOG_OLD_CHARS", default), default=default)


def _truncate_serialized_text(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    # Silent truncation: never inject a visible "<< N Characters hidden >>" marker.
    return truncate_text_by_ratio(text, limit, "", ratio=0.3)


def _trim_old_items(
    items: list[dict[str, Any]],
    *,
    live_items: int | None = None,
    old_chars: int | None = None,
) -> list[dict[str, Any]]:
    """Shorten old serialized items; the live log itself is never touched."""
    live = _log_live_items() if live_items is None else live_items
    chars = _log_old_chars() if old_chars is None else old_chars
    if chars <= 0:
        return list(items)

    cutoff = max(0, len(items) - live)
    out: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if index >= cutoff:
            out.append(item)
            continue
        trimmed = dict(item)
        # Answers are never shortened: an answer inside the visible window must
        # survive at full length, and a user copying it must get the whole text.
        if trimmed.get("type") != "response" and isinstance(trimmed.get("content"), str):
            trimmed["content"] = _truncate_serialized_text(trimmed["content"], chars)
        kvps = trimmed.get("kvps")
        if isinstance(kvps, dict):
            trimmed["kvps"] = {
                key: _truncate_serialized_text(value, chars) if isinstance(value, str) else value
                for key, value in kvps.items()
            }
        out.append(trimmed)
    return out


def _consume_pending_updates(
    updates: list[int],
    start_no: int,
    total: int,
    *,
    raw_window: int,
    distinct_cap: int,
) -> tuple[list[int], int]:
    """Select distinct row ids in first-seen order and advance by RAW updates.

    ``updates`` holds one entry per update event, so repeats of a row occupy
    separate positions. Advancing the cursor by the number of DISTINCT rows
    replayed trailing events of the last shipped row (measured: ``[X,A,A,B]``
    from cursor 1 returned ``A,B`` then ``B`` again). Consumption therefore
    walks raw positions and stops only before the first position whose row is
    NOT already selected once ``distinct_cap`` rows are collected: trailing
    repeats of shipped rows are consumed with them, and the next poll resumes
    exactly at the next unseen row. Out-of-range positions cannot select a row
    and are consumed. ``distinct_cap <= 0`` means "no distinct-row cap".
    """
    end = start_no
    selected: list[int] = []
    seen: set[int] = set()
    for cursor in updates[start_no : start_no + raw_window]:
        if 0 <= cursor < total and cursor not in seen:
            if distinct_cap > 0 and len(selected) >= distinct_cap:
                break
            seen.add(cursor)
            selected.append(cursor)
        end += 1
    return selected, end


def _capture_log_window(log: Any) -> tuple[list[Any], list[int], str]:
    with log._lock:
        return list(log.logs), list(log.updates), log.guid


def _windowed_log_output(
    log: Any,
    from_no: int = 0,
    limit: int = 0,
    page_from_no: int | None = None,
    captured: tuple[list[Any], list[int], str] | None = None,
) -> Any:
    """Serialized log window.

    ``start`` is an item-space offset (page older rows with it); ``end`` stays the
    update cursor the client keeps in ``log_version``.
    """
    from helpers.log import LogOutput

    limit_no = _coerce_non_negative_int(limit, default=0)
    start_no = _coerce_non_negative_int(from_no, default=0)

    items, updates, _ = captured if captured is not None else _capture_log_window(log)
    version = len(updates)
    total = len(items)
    # A client cursor from another update space (daemon restart, log reset) can
    # sit past the end: `updates[start_no:]` would be empty forever. Treat such a
    # cursor as "no cursor" and hand back a full window instead.
    if start_no > version:
        start_no = 0

    def serialize(slice_start: int, slice_end: int) -> list[dict[str, Any]]:
        # `LogItem.output()` copies content references; the point is to do it for
        # the window only, never for a 1000-item chat that yields 60 rows.
        return _trim_old_items(
            [item.output() for item in items[slice_start:slice_end]]
        )

    def serialize_selected(nos: list[int], cap: int) -> "LogOutput":
        """Ship the touched rows themselves, newest first-cut under ``cap``.

        `updates` is a SPARSE list of row indices: the rows between two touched
        rows were never changed by those updates. Serialising the contiguous
        span `first..last` shipped every row in between -- one update to row 5
        plus one to row 90 sent 86 rows, 84 of which nobody touched (measured
        1.5 MB on a 1000-item chat). Ship only the touched rows: smaller, and
        nothing is lost.

        The cap only matters for a pathological backlog: more than `cap`
        distinct rows changed between two client polls. The newest rows win. A
        skipped older row is NOT re-delivered by a later push -- the server
        cursor has already advanced past its update -- so it is recoverable
        only through item-space paging via `log_start`.
        """
        keep = sorted(nos)
        if cap > 0 and len(keep) > cap:
            keep = keep[-cap:]
        return LogOutput(
            items=_trim_old_items([items[index].output() for index in keep]),
            start=keep[0],
            end=version,
        )

    if limit_no > 0:
        if page_from_no is not None and page_from_no >= 0:
            offset = min(_coerce_non_negative_int(page_from_no, default=0), total)
            end = min(total, offset + limit_no)
            return LogOutput(items=serialize(offset, end), start=offset, end=version)

        # A limited poll must report the cursor it actually consumed. Reporting
        # `end=version` after scanning only `limit_no` updates dropped every
        # update in between -- silent row loss for the shipped client, which
        # sends `log_limit: 6`.
        if start_no <= 0:
            # No cursor: the caller is asking for "the current state", so ship the
            # NEWEST rows. Taking the head shipped the chat's first rows --
            # `sync-store` then treated the first answer as the server's copy and
            # forced a full resync on every turn.
            window = list(updates)
            consumed = window[-limit_no:] if len(window) > limit_no else window
            # `end` must agree with the rows shipped AND must not move backwards:
            # the client compares `payload.log_from <= inFlight.log_from` and
            # treats a lower value as stale. Shipping the newest rows therefore
            # means the cursor is current; the skipped middle is reachable only by
            # explicit `log_page_from` paging, which is the documented contract.
            next_version = len(updates)
            selected_nos: list[int] = []
            seen: set[int] = set()
            for cursor in consumed:
                if 0 <= cursor < total and cursor not in seen:
                    seen.add(cursor)
                    selected_nos.append(cursor)
        else:
            # A real cursor means "updates I have not seen": consume a raw slice
            # of `limit_no` update events, dedupe the rows for shipping, and
            # advance by the RAW positions actually consumed. Advancing by the
            # distinct count replayed a repeated row's later events.
            selected_nos, next_version = _consume_pending_updates(
                updates,
                start_no,
                total,
                raw_window=max(0, min(limit_no, len(updates) - start_no)),
                distinct_cap=limit_no,
            )
        if selected_nos:
            output = serialize_selected(selected_nos, limit_no)
            # Same sparse rule as the incremental branch: the caller asked for
            # `limit_no` updates, not for every row between the first and last.
            return LogOutput(items=output.items, start=output.start, end=next_version)
        return LogOutput(items=[], start=min(start_no, total), end=next_version)

    if start_no > 0:
        # Incremental poll: only the rows whose updates landed after the cursor.
        # Advance the cursor by RAW update positions, not by the number of distinct
        # shipped rows (see `_consume_pending_updates`).
        window = _log_window_size()
        selected_nos, next_version = _consume_pending_updates(
            updates,
            start_no,
            total,
            raw_window=max(0, len(updates) - start_no),
            distinct_cap=window,
        )
        if selected_nos:
            # Ship OLDEST-FIRST, capped at the window. An incremental caller reads
            # deltas in order, so the oldest are the ones it must get first.
            output = serialize_selected(selected_nos, len(selected_nos))
            return LogOutput(
                items=output.items, start=output.start, end=next_version
            )
        return LogOutput(items=[], start=min(start_no, total), end=next_version)

    window_size = _log_window_size()
    if window_size > 0 and total > window_size:
        offset = total - window_size
    else:
        offset = 0
    return LogOutput(items=serialize(offset, total), start=offset, end=version)


async def build_snapshot_from_request(
    *, request: StateRequestV1, include_collections: bool = True
) -> SnapshotV1:
    """Build a poll-shaped snapshot for both /poll and state_push."""

    localization = Localization.get()
    previous_timezone = localization.get_timezone()
    localization.set_timezone(request.timezone, persist=False)
    current_timezone = localization.get_timezone()
    if current_timezone != previous_timezone:
        _notify_timezone_changed(previous_timezone, current_timezone)

    ctxid = request.context if isinstance(request.context, str) else ""
    ctxid = ctxid.strip()

    from_no = _coerce_non_negative_int(request.log_from, default=0)
    notifications_from_no = _coerce_non_negative_int(request.notifications_from, default=0)

    if include_collections:
        _prune_missing_saved_contexts()

    active_context = AgentContext.get(ctxid) if ctxid else None
    if ctxid and active_context is None:
        # Lazy chats: hydrate only the selected chat, not the whole history.
        from helpers import persist_chat

        active_context = await asyncio.to_thread(persist_chat.load_chat, ctxid)

    log_guid = ""
    if active_context:
        captured = _capture_log_window(active_context.log)
        log_guid = captured[2]
        log_output = _windowed_log_output(
            active_context.log,
            from_no,
            request.log_limit,
            page_from_no=request.log_page_from if request.log_page_from >= 0 else None,
            captured=captured,
        )
        logs = log_output.items
        log_end = log_output.end
        log_start = log_output.start
    else:
        logs = []
        log_end = 0
        log_start = 0

    notification_manager = AgentContext.get_notification_manager()
    notifications, notifications_guid, notifications_version = (
        notification_manager.output_with_state(start=notifications_from_no)
    )

    scheduler = TaskScheduler.get()

    ctxs: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    processed_contexts: set[str] = set()
    agent_profile_labels = _get_agent_profile_labels() if include_collections else {}

    all_ctxs = AgentContext.all() if include_collections else []
    for ctx in all_ctxs:
        if ctx.id in processed_contexts:
            continue

        if ctx.type == AgentContextType.BACKGROUND:
            processed_contexts.add(ctx.id)
            continue

        context_data = ctx.output()
        _apply_agent_profile_metadata(context_data, ctx, agent_profile_labels)

        context_task = scheduler.get_task_by_uuid(ctx.id)
        is_task_context = context_task is not None and context_task.context_id == ctx.id

        if not is_task_context:
            ctxs.append(context_data)
        else:
            task_details = scheduler.serialize_task(ctx.id)
            if task_details:
                context_data.update(
                    {
                        "task_name": task_details.get("name"),
                        "uuid": task_details.get("uuid"),
                        "state": task_details.get("state"),
                        "type": task_details.get("type"),
                        "system_prompt": task_details.get("system_prompt"),
                        "prompt": task_details.get("prompt"),
                        "last_run": task_details.get("last_run"),
                        "last_result": task_details.get("last_result"),
                        "attachments": task_details.get("attachments", []),
                        "context_id": task_details.get("context_id"),
                    }
                )

                if task_details.get("type") == "scheduled":
                    context_data["schedule"] = task_details.get("schedule")
                elif task_details.get("type") == "planned":
                    context_data["plan"] = task_details.get("plan")
                else:
                    context_data["token"] = task_details.get("token")

            tasks.append(context_data)

        processed_contexts.add(ctx.id)

    if include_collections and env_flag("A0_LAZY_CHATS"):
        # Saved chats that are not hydrated yet still belong in the sidebar.
        from helpers import persist_chat

        for row in persist_chat.indexed_chat_outputs():
            row_id = str(row.get("id") or "")
            if not row_id or row_id in processed_contexts:
                continue
            processed_contexts.add(row_id)
            ctxs.append(row)

    ctxs.sort(key=lambda row: _instant_key(row.get("created_at")), reverse=True)
    tasks.sort(key=lambda row: _instant_key(row.get("created_at")), reverse=True)

    snapshot: SnapshotV1 = {
        "deselect_chat": bool(ctxid) and active_context is None,
        "context": active_context.id if active_context else "",
        "contexts": ctxs if include_collections else None,
        "tasks": tasks if include_collections else None,
        "logs": logs,
        "log_guid": log_guid,
        "log_version": log_end,
        "log_start": log_start,
        "log_progress": active_context.log.progress if active_context else 0,
        "log_progress_active": bool(active_context.log.progress_active) if active_context else False,
        "turn_active": _context_turn_active(active_context),
        "paused": active_context.paused if active_context else False,
        "notifications": notifications,
        "notifications_guid": notifications_guid,
        "notifications_version": notifications_version,
    }

    validate_snapshot_schema_v1(snapshot)
    return snapshot


def _context_turn_active(ctx: Any) -> bool:
    """True while a monologue is actually running for *ctx*.

    Two signals are rejected here, both measured:
    * `log.progress_active` is re-armed by EVERY logged item, so post-turn
      informational steps leave it stuck True.
    * `ctx.is_running()` stays true through `monologue_end`, because agent.py gates
      that hook on task liveness -- so plugin steps emitted there would still
      report a live turn.

    The live agent's `_turn_active` is set False in agent.py immediately before
    the monologue_end hooks run, which is exactly the boundary the transcript
    needs. `streaming_agent` names the agent that ran the turn; `agent0` is the
    root fallback.
    """
    if ctx is None:
        return False
    # `streaming_agent` is the agent that actually entered `monologue()` for this
    # context (set at agent.py:739, cleared at :1068). It is authoritative when a
    # context is driving a non-root agent; `agent0` is the fallback for a context
    # that has never streamed.
    agent = getattr(ctx, "streaming_agent", None) or getattr(ctx, "agent0", None)
    if agent is not None and hasattr(agent, "_turn_active"):
        return bool(getattr(agent, "_turn_active"))
    try:
        return bool(ctx.is_running())
    except Exception:
        return False


def _notify_timezone_changed(previous_timezone: str, current_timezone: str) -> None:
    try:
        from helpers import plugins

        plugins.call_plugin_hook(
            "timezone_changed",
            None,
            previous_timezone=previous_timezone,
            timezone=current_timezone,
        )
    except Exception:
        return


async def build_snapshot(
    *,
    context: str | None,
    log_from: int,
    notifications_from: int,
    timezone: str | None,
    log_limit: int = 0,
    log_page_from: int = -1,
    include_collections: bool = True,
) -> SnapshotV1:
    request = _coerce_state_request_inputs(
        context=context,
        log_from=log_from,
        notifications_from=notifications_from,
        timezone=timezone,
        log_limit=log_limit,
        log_page_from=log_page_from,
    )
    return await build_snapshot_from_request(
        request=request, include_collections=include_collections
    )

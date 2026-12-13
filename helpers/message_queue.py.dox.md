# message_queue.py DOX

## Purpose

- Own the `message_queue.py` helper module.
- This module stores and drains queued user messages for a context.
- Keep this file-level DOX profile synchronized with `message_queue.py` because this directory is intentionally flat.

## Ownership

- `message_queue.py` owns the runtime implementation.
- `message_queue.py.dox.md` owns durable notes about responsibilities, contracts, side effects, and verification for that implementation.
- Top-level functions:
- `get_queue(context: 'AgentContext') -> list`: Get current queue from context.data.
- `_get_next_seq(context: 'AgentContext') -> int`: Get next sequence number.
- `_sync_output(context: 'AgentContext')`: Sync queue to output_data for frontend polling.
- `add(context: 'AgentContext', text: str, attachments: list[str] | None=..., item_id: str | None=...) -> dict`: Add message to queue. Attachments should be filenames, will be converted to full paths.
- `remove(context: 'AgentContext', item_id: str | None=...) -> int`: Remove item(s). If item_id is None, clears all. Returns remaining count.
- `pop_first(context: 'AgentContext') -> dict | None`: Remove and return first item.
- `pop_item(context: 'AgentContext', item_id: str) -> dict | None`: Remove and return specific item.
- `has_queue(context: 'AgentContext') -> bool`: Check if queue has items.
- `log_user_message(context: 'AgentContext', message: str, attachment_paths: list[str], message_id: str | None=..., source: str=...)`: Log user message to console and UI; return its log item. Used by message API and queue processing.
- `send_selected(context: 'AgentContext', item_id: str | None=...)`: Pop and admit a selected message, or the first item when no ID is supplied. Returns the item only when it was dispatched; an unusable entry is consumed and reported as not sent.
- `send_next(context: 'AgentContext') -> bool`: Send exactly one usable queued message, dropping unusable heads under one locked queue read. Returns True only when a message was dispatched; False means nothing was sent. Entries added after the call started are not drained by it, and a reset between admission and dispatch aborts instead of admitting a post-reset item.
- `send_all_aggregated(context: 'AgentContext') -> int`: Aggregate and send all queued messages as one. Returns the number of usable entries that produced content, or 0 when the batch had no usable text or attachments and was dropped without a turn. Malformed entries are never counted as sent.
- Notable constants/configuration names: `QUEUE_KEY`, `QUEUE_SEQ_KEY`, `UPLOAD_FOLDER`.

## Runtime Contracts

- Helper modules own reusable framework APIs and must preserve public callers unless all callers, tests, and docs are updated together.
- Queue mutations, reset clearing, and output mirror publication share the queue lock. Both send modes take a chat admission receipt and a queue clear generation. A pre-admission failure requeues at the front only in the same uncleared queue; reset, replacement, or a post-admission error never resurrects the popped items. Send-all remains one aggregated message.
- Drain honesty: a drain call reports success only when a message was dispatched. Entries that cannot form a message (`None`/non-dicts, whitespace/empty text with no attachments, structured text) are **permanently removed from the queue** (never requeued) and each removal is logged with a warning, including inside a mixed or all-unusable batch, rather than dispatched as a blank turn or counted as sent. Recoverable legacy shapes are preserved: a numeric `text` is sent as its string form and a single string `attachments` value is treated as one filename. A dispatched entry that lacked an id is returned with the generated id written back, so HTTP/connector responses report the effective id. Valid queued items keep their producer id; aggregated batches mint one id for the combined message and report only the entries that produced content.
- Update this file whenever public functions, classes, persistence behavior, path/security assumptions, side effects, or cross-module contracts change.
- Observed side-effect areas: filesystem reads, filesystem deletion, settings/state persistence.
- Imported dependency areas include: `helpers`, `helpers.print_style`, `os`, `typing`, `uuid`.

## Key Concepts

- Important called helpers/classes observed in the source: `context.set_data`, `get_queue`, `context.set_output_data`, `_sync_output`, `queue.pop`, `context.log.log`, `log_user_message`, `context.communicate_human`, `pop_first`, `has_queue`, `join`, `context.get_data`, `att.startswith`, `_get_next_seq`, `uuid.uuid4`, `UserMessage`, `send_message`, `guids.generate_id`, `os.path.basename`, `PrintStyle`.
- Keep request/response, tool, or helper semantics documented here at the same time as source changes.

## Work Guidance

- Preserve public helper APIs used by core code and plugins unless every caller is updated.
- Keep path, auth, secret, persistence, network, and subprocess behavior explicit and bounded.
- Prefer adding cohesive helper functions here only when behavior is reused across modules.

## Verification

- Run targeted tests for changed helper behavior; run security regressions for auth, filesystem, WebSocket, tunnel, upload, or secret-handling helpers.
- No direct test reference was found by name search; choose the nearest behavioral test or perform a focused smoke check.

## Child DOX Index

No child DOX files.

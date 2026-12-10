import os
import threading
import uuid
from typing import TYPE_CHECKING
from helpers import files, guids

if TYPE_CHECKING:
    from agent import AgentContext

from helpers.print_style import PrintStyle

QUEUE_KEY = "message_queue"
QUEUE_SEQ_KEY = "message_queue_seq"
UPLOAD_FOLDER = files.get_abs_path("usr/uploads")


def get_queue(context: "AgentContext") -> list:
    """Get a COPY of the queue.

    Returning the stored list let every caller mutate shared state in place:
    `pop_first` did `queue.pop(0)` on the value inside `context.data`, so any
    snapshot taken earlier (a UI render, a batch drain iterating `items`) changed
    under it, and two concurrent drains could both "pop" the same object.
    """
    return list(context.get_data(QUEUE_KEY) or [])


def _get_next_seq(context: "AgentContext") -> int:
    """Get next sequence number.

    Locked: two concurrent adds read the same value, both wrote `n+1`, and the
    queued items collided on `seq` -- so "order" in the UI was ambiguous.
    """
    with _queue_lock:
        seq = (context.get_data(QUEUE_SEQ_KEY) or 0) + 1
        context.set_data(QUEUE_SEQ_KEY, seq)
        return seq


# Serialises the queue's read-modify-write cycles. Every mutator below clones,
# mutates and writes back, so without it a concurrent add/pop loses an item.
_queue_lock = threading.RLock()


def _sync_output(context: "AgentContext"):
    """Sync queue to output_data for frontend polling."""
    # Read under the lock: `get_queue` returns a copy, and reading it outside
    # meant a concurrent add/pop left the client-visible queue skewed (missing an
    # item) until the *next* mutation happened to re-sync it.
    with _queue_lock:
        queue = list(context.get_data(QUEUE_KEY) or [])
    # Truncate text for frontend display
    truncated = []
    for item in queue:
        # Tolerate a malformed entry instead of raising: `_sync_output` runs on
        # every queue mutation, so one item without "text" (a hand-written state
        # file, an older schema) used to break the whole sync and every caller that
        # followed it — including the drain that had already popped the item.
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        text = text if isinstance(text, str) else ""
        attachments = item.get("attachments")
        attachments = attachments if isinstance(attachments, list) else []
        truncated.append({
            "id": item.get("id") or "",
            "seq": item.get("seq", 0) or 0,
            "text": f"{text[:100]}..." if len(text) > 100 else text,
            "attachments": [str(a).split("/")[-1] for a in attachments],
            "attachment_count": len(attachments),
        })
    context.set_output_data(QUEUE_KEY, truncated)


def add(
    context: "AgentContext",
    text: str,
    attachments: list[str] | None = None,
    item_id: str | None = None,
) -> dict:
    """Add message to queue. Attachments should be filenames, will be converted to full paths."""
    # Convert filenames to full paths
    full_paths = []
    for att in (attachments or []):
        # Non-string entries (an object from the composer, a None hole) used to
        # raise AttributeError on .startswith and drop the whole queued message.
        if not isinstance(att, str) or not att:
            continue
        if att.startswith("/"):
            full_paths.append(att)
        else:
            full_paths.append(f"{UPLOAD_FOLDER}/{att}")
    
    # A chat that is already running routes the composer here instead of the send
    # path, so this is the ONLY place a queued paste is visible before it is
    # written to chat.json (`output_data`) and later logged. Redact before storing.
    try:
        from helpers import secret_paste

        text, _ = secret_paste.stash_pasted_secrets(
            text, getattr(context, "id", "") or ""
        )
    except Exception as exc:
        # Failing open here persisted the raw credential into `data` AND into
        # `output_data` (which is serialised into chat.json) -- the exact leak
        # the stash exists to prevent. Fail CLOSED instead: drop the queued text
        # rather than store a secret in plaintext, and say so.
        from helpers.print_style import PrintStyle

        PrintStyle.error(f"message_queue: refusing to queue text, secret redaction failed: {exc}")
        text = "[message not queued: secret redaction failed]"

    # `seq` is allocated INSIDE the append's lock window, not before it. Allocating
    # it separately (the previous shape: `"seq": _get_next_seq(context)` in the dict
    # literal, then a second `with _queue_lock:`) left a gap between "took seq=1" and
    # "appended", so a second add could take seq=2 and append first — the queue then
    # read [seq 2, seq 1] and `seq` no longer described queue order. Forcing that
    # interleave produced `[B seq=2, A seq=1]` on the old code.
    # Read-modify-write under a lock. `add` used to clone the queue (`get_queue`
    # returns a copy), append, then write the whole list back, so two concurrent
    # adds -- the WebUI queue API and a send, or two tabs -- lost one message:
    # measured by interleaving, [a,b] became [b].
    with _queue_lock:
        item = {
            "id": item_id or guids.generate_id(),
            "seq": _get_next_seq(context),
            "text": text,
            "attachments": full_paths,
        }
        queue = list(context.get_data(QUEUE_KEY) or [])
        queue.append(item)
        context.set_data(QUEUE_KEY, queue)
    _sync_output(context)
    return item


def clear(context: "AgentContext") -> None:
    """Drop the whole queue (used when a chat is reset)."""
    context.set_data(QUEUE_KEY, [])
    context.set_output_data(QUEUE_KEY, [])


def remove(context: "AgentContext", item_id: str | None = None) -> int:
    """Remove item(s). If item_id is None, clears all. Returns remaining count.

    An EMPTY STRING is not "clear all": the UI sends whatever it rendered as the
    row id, and `_sync_output` falls back to `""` for an entry without one, so a
    single click on such a row used to wipe the entire queue.
    """
    if item_id is None:
        with _queue_lock:
            context.set_data(QUEUE_KEY, [])
            context.set_output_data(QUEUE_KEY, [])
        return 0
    if not isinstance(item_id, str) or not item_id.strip():
        # Nothing identifiable to remove: leave the queue untouched.
        return len(get_queue(context))
    # `.get()`: a malformed entry must not raise here, because the surviving items
    # are written back below and a raise would lose the whole queue.
    with _queue_lock:
        queue = [
            i for i in list(context.get_data(QUEUE_KEY) or [])
            if not isinstance(i, dict) or i.get("id") != item_id
        ]
        context.set_data(QUEUE_KEY, queue)
    _sync_output(context)
    return len(queue)


def pop_first(context: "AgentContext") -> dict | None:
    """Remove and return first item."""
    with _queue_lock:
        queue = list(context.get_data(QUEUE_KEY) or [])
        if not queue:
            return None
        item = queue.pop(0)
        context.set_data(QUEUE_KEY, queue)
    _sync_output(context)
    return item


def pop_item(context: "AgentContext", item_id: str) -> dict | None:
    """Remove and return specific item."""
    removed = None
    with _queue_lock:
        queue = list(context.get_data(QUEUE_KEY) or [])
        for i, entry in enumerate(queue):
            if isinstance(entry, dict) and entry.get("id") == item_id:
                removed = queue.pop(i)
                context.set_data(QUEUE_KEY, queue)
                break
    if removed is not None:
        _sync_output(context)
    return removed


def has_queue(context: "AgentContext") -> bool:
    """Check if queue has items."""
    return len(get_queue(context)) > 0


def log_user_message(
    context: "AgentContext",
    message: str,
    attachment_paths: list[str],
    message_id: str | None = None,
    source: str = "",
):
    """Log user message to console and UI. Used by message API and queue processing."""
    # Prepare attachment filenames for logging
    attachment_filenames = (
        [os.path.basename(path) for path in attachment_paths if isinstance(path, str)]
        if attachment_paths
        else []
    )
    
    # Print to console
    label = f"User message{source}:"
    PrintStyle(
        background_color="#6C3483", font_color="white", bold=True, padding=True
    ).print(label)
    PrintStyle(font_color="white", padding=False).print(f"> {message}")
    if attachment_filenames:
        PrintStyle(font_color="white", padding=False).print("Attachments:")
        for filename in attachment_filenames:
            PrintStyle(font_color="white", padding=False).print(f"- {filename}")
    
    # Log to UI
    context.log.log(
        type="user",
        heading="",
        content=message,
        kvps={"attachments": attachment_filenames},
        id=message_id,
    )


def send_message(context: "AgentContext", item: dict, source: str = " (from queue)"):
    """Send a single queued message (log + communicate)."""
    from agent import UserMessage  # Import here to avoid circular import

    # The caller has already popped this entry, so a malformed payload must not
    # raise here: it would abort the drain loop with the message silently gone.
    if not isinstance(item, dict):
        return
    message = item.get("text", "")
    message = message if isinstance(message, str) else str(message or "")
    attachments = item.get("attachments")
    attachments = (
        [a for a in attachments if isinstance(a, str)]
        if isinstance(attachments, list)
        else []
    )
    # The queued item already has a stable id. Minting a fresh uuid here discarded
    # it, so a queue drain that retried the same item produced a second log row and
    # a second turn instead of being recognised as the same message.
    msg_id = str(item.get("id") or uuid.uuid4())
    try:
        log_user_message(context, message, attachments, message_id=msg_id, source=source)
        context.communicate(UserMessage(message, attachments, id=msg_id))
    except Exception:
        # The caller already popped this item; a dispatch failure used to lose it
        # silently (empty queue, orphan user row, no retry). Put it back in front
        # and re-raise so the caller can report the failure.
        with _queue_lock:
            current = list(context.get_data(QUEUE_KEY) or [])
            context.set_data(QUEUE_KEY, [item] + current)
        _sync_output(context)
        raise


def send_next(context: "AgentContext") -> bool:
    """Send next queued message. Returns True if sent, False if queue empty."""
    if not has_queue(context):
        return False
    item = pop_first(context)
    # `if item:` discarded a falsy-but-present entry (`{}`, `0`, `""`): it had
    # already been popped, so the message was lost and the caller was told
    # "queue empty". Guard on the pop result instead.
    if item is None:
        return False
    send_message(context, item)
    return True


def send_all_aggregated(context: "AgentContext") -> int:
    """Aggregate and send all queued messages as one. Returns count of items sent."""
    from agent import UserMessage  # Import here to avoid circular import
    
    if not has_queue(context):
        return 0
    
    # Snapshot under the lock and remove in one step, so a concurrent add cannot
    # be swept into this batch (and so the snapshot is what we put back on
    # failure).
    with _queue_lock:
        items = list(context.get_data(QUEUE_KEY) or [])
        context.set_data(QUEUE_KEY, [])
    _sync_output(context)
    items = [i for i in items if i is not None]
    
    # Combine texts with separator
    # The items were ALREADY popped from storage, so a KeyError here would lose
    # every queued message permanently. Skip non-dicts and missing text.
    text = "\n\n---\n\n".join(
        i["text"] for i in items
        if isinstance(i, dict) and isinstance(i.get("text"), str) and i["text"]
    )
    # De-duplicate: the same file attached to several queued messages was passed to
    # the model twice (two identical attachments on one turn). Non-list attachments
    # used to iterate the raw value (a str split into characters) and unhashable
    # values raised TypeError; both lost the whole already-popped batch.
    attachments: list = []
    for i in items:
        if not isinstance(i, dict):
            continue
        cached = i.get("attachments")
        if not isinstance(cached, list):
            continue
        for a in cached:
            # `log_user_message` calls os.path.basename(path) on each entry, so a
            # dict/number reaching this list raised TypeError after the pop.
            if isinstance(a, str) and a and a not in attachments:
                attachments.append(a)

    if not text.strip() and not attachments:
        # Nothing to send: the items were popped already, so returning the count
        # without a turn avoids an empty message that the model has to interpret.
        return len(items)

    msg_id = str(uuid.uuid4())
    try:
        log_user_message(context, text, attachments, message_id=msg_id, source=" (queued batch)")
        context.communicate(UserMessage(text, attachments, id=msg_id))
    except Exception:
        # Pop-before-dispatch lost the whole batch on any raise (killed context,
        # dispatch error): the queue was already empty and the user row was
        # already logged, so the messages were gone with no retry. Put them back,
        # ahead of anything queued in the meantime, and let the caller see it.
        with _queue_lock:
            current = list(context.get_data(QUEUE_KEY) or [])
            context.set_data(QUEUE_KEY, items + current)
        _sync_output(context)
        raise
    return len(items)

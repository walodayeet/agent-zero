import os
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
    """Get next sequence number."""
    seq = context.get_data(QUEUE_SEQ_KEY) or 0
    seq += 1
    context.set_data(QUEUE_SEQ_KEY, seq)
    return seq


def _sync_output(context: "AgentContext"):
    """Sync queue to output_data for frontend polling."""
    queue = get_queue(context)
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
    queue = get_queue(context)
    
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
    
    item = {
        "id": item_id or guids.generate_id(),
        "seq": _get_next_seq(context),
        "text": text,
        "attachments": full_paths,
    }
    queue.append(item)
    context.set_data(QUEUE_KEY, queue)
    _sync_output(context)
    return item


def clear(context: "AgentContext") -> None:
    """Drop the whole queue (used when a chat is reset)."""
    context.set_data(QUEUE_KEY, [])
    context.set_output_data(QUEUE_KEY, [])


def remove(context: "AgentContext", item_id: str | None = None) -> int:
    """Remove item(s). If item_id is None, clears all. Returns remaining count."""
    if not item_id:
        context.set_data(QUEUE_KEY, [])
        context.set_output_data(QUEUE_KEY, [])
        return 0
    # `.get()`: a malformed entry must not raise here, because the surviving items
    # are written back below and a raise would lose the whole queue.
    queue = [
        i for i in get_queue(context)
        if not isinstance(i, dict) or i.get("id") != item_id
    ]
    context.set_data(QUEUE_KEY, queue)
    _sync_output(context)
    return len(queue)


def pop_first(context: "AgentContext") -> dict | None:
    """Remove and return first item."""
    queue = get_queue(context)
    if not queue:
        return None
    item = queue.pop(0)
    context.set_data(QUEUE_KEY, queue)
    _sync_output(context)
    return item


def pop_item(context: "AgentContext", item_id: str) -> dict | None:
    """Remove and return specific item."""
    queue = get_queue(context)
    for i, item in enumerate(queue):
        if isinstance(item, dict) and item.get("id") == item_id:
            queue.pop(i)
            context.set_data(QUEUE_KEY, queue)
            _sync_output(context)
            return item
    return None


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
    log_user_message(context, message, attachments, message_id=msg_id, source=source)
    context.communicate(UserMessage(message, attachments, id=msg_id))


def send_next(context: "AgentContext") -> bool:
    """Send next queued message. Returns True if sent, False if queue empty."""
    if not has_queue(context):
        return False
    item = pop_first(context)
    if item:
        send_message(context, item)
        return True
    return False


def send_all_aggregated(context: "AgentContext") -> int:
    """Aggregate and send all queued messages as one. Returns count of items sent."""
    from agent import UserMessage  # Import here to avoid circular import
    
    if not has_queue(context):
        return 0
    
    items = []
    while has_queue(context):
        items.append(pop_first(context))
    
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
    log_user_message(context, text, attachments, message_id=msg_id, source=" (queued batch)")
    context.communicate(UserMessage(text, attachments, id=msg_id))
    return len(items)

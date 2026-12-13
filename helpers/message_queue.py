import os
import threading
import uuid
from typing import TYPE_CHECKING
from helpers import files, guids
from helpers.message_admission import MessageAdmission

if TYPE_CHECKING:
    from agent import AgentContext, UserMessage
    from helpers.log import LogItem

from helpers.print_style import PrintStyle

QUEUE_KEY = "message_queue"
QUEUE_SEQ_KEY = "message_queue_seq"
_QUEUE_CLEAR_GENERATION = "_message_queue_clear_generation"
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
        truncated = []
        for item in queue:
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
    with _queue_lock:
        context.set_data(_QUEUE_CLEAR_GENERATION, (context.get_data(_QUEUE_CLEAR_GENERATION) or 0) + 1)
        context.set_data(QUEUE_KEY, [])
        context.set_output_data(QUEUE_KEY, [])


def remove(context: "AgentContext", item_id: str | None = None) -> int:
    """Remove item(s). If item_id is None, clears all. Returns remaining count.

    An EMPTY STRING is not "clear all": the UI sends whatever it rendered as the
    row id, and `_sync_output` falls back to `""` for an entry without one, so a
    single click on such a row used to wipe the entire queue.
    """
    if item_id is None:
        clear(context)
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
    *, expected_guid: str | None = None, admission_pending: bool = False,
) -> "LogItem":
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
    
    # Log to UI.
    log_options = {} if expected_guid is None else {"expected_guid": expected_guid}
    if admission_pending:
        log_options["admission_pending"] = True
    return context.log.log(
        type="user",
        heading="",
        content=message,
        kvps={"attachments": attachment_filenames},
        id=message_id,
        **log_options,
    )


def _entry_payload(item) -> tuple[str, list[str]] | None:
    """Return the sendable payload of a queued entry, or None when unusable.

    The only shape `add()` has ever written is a dict with a string ``text`` and
    a list of string ``attachments`` (checked against the file's whole history).
    A missing ``id``/``seq`` is tolerated; a missing/blank text with at least one
    attachment is a legitimate attachment-only message and stays sendable.
    A numeric ``text`` is recovered as its string form (older writers dispatched
    it with ``str()``), and a single string ``attachments`` value is recovered as
    a one-element list. Structured text (dict/list) is not a user message and is
    not invented into one.
    """
    if not isinstance(item, dict):
        return None
    text = item.get("text")
    if isinstance(text, str):
        message = text
    elif isinstance(text, (int, float)) and not isinstance(text, bool):
        message = str(text)
    else:
        message = ""
    raw_attachments = item.get("attachments")
    if isinstance(raw_attachments, list):
        attachments = [a for a in raw_attachments if isinstance(a, str) and a]
    elif isinstance(raw_attachments, str) and raw_attachments:
        attachments = [raw_attachments]
    else:
        attachments = []
    if not message.strip() and not attachments:
        return None
    return message, attachments


def _send_queued_item(context: "AgentContext", item: dict, admission: MessageAdmission,
                      clear_generation: int | None) -> bool:
    """Send one previously popped item. Returns True when a message dispatched.

    The caller has already popped this entry, so a malformed payload cannot be
    put back without making the drain loop spin on it forever. Drop it instead
    and report False: a caller that says "sent" for an entry nobody ever
    received turns queue corruption into a silent lost message.
    """
    from agent import UserMessage  # Import here to avoid circular import

    payload = _entry_payload(item)
    if payload is None:
        PrintStyle.warning("message_queue: dropping unusable queued entry")
        return False
    message, attachments = payload
    # The queued item already has a stable id. Minting a fresh uuid here discarded
    # it, so a queue drain that retried the same item produced a second log row and
    # a second turn instead of being recognised as the same message.
    msg_id = str(item.get("id") or uuid.uuid4())
    # Write the effective id back into the returned entry. The caller has already
    # popped it and reports `item["id"]` after admission; a missing id used to
    # raise KeyError in the HTTP handler AFTER the turn was committed, while the
    # WS handler silently returned None. The entry is no longer in the queue, so
    # this only fixes the response, not the dispatch.
    item["id"] = msg_id
    _dispatch_queued(context, UserMessage(message, attachments, id=msg_id), [item], " (from queue)",
                     admission, clear_generation)
    return True


def _dispatch_queued(context: "AgentContext", message: "UserMessage", items: list,
                     source: str, admission: MessageAdmission, clear_generation: int | None) -> None:
    try:
        admission.check_current()
        row = log_user_message(
            context, message.message, message.attachments, message_id=message.id, source=source,
            expected_guid=admission.guid,
        )
        admission.dispatch(message, row, context.communicate_human)
    except BaseException:
        # Requeue only a rejected send on the same, uncleared queue. A post-start
        # extension failure does not revoke an admitted send.
        if not admission.committed and admission.is_current(require_idle=False):
            with _queue_lock:
                if (
                    context.get_data(_QUEUE_CLEAR_GENERATION) == clear_generation
                    and context.log.guid == admission.guid
                ):
                    current = list(context.get_data(QUEUE_KEY) or [])
                    context.set_data(QUEUE_KEY, items + current)
                    _sync_output(context)
        raise


def send_selected(context: "AgentContext", item_id: str | None = None) -> dict | None:
    """Pop and admit one item, returning it only when it was actually dispatched.

    A `None` head is a popped entry, not an empty queue, so it gets the same
    removal warning as every other unusable entry instead of vanishing silently.
    """
    admission = MessageAdmission(context, context.log.guid, None)
    admission.check_current()
    dropped_head = False
    with _queue_lock:
        if context.log.guid != admission.guid:
            raise RuntimeError("Chat changed before message admission")
        clear_generation = context.get_data(_QUEUE_CLEAR_GENERATION)
        if item_id:
            item = pop_item(context, item_id)
        else:
            queue = list(context.get_data(QUEUE_KEY) or [])
            if not queue:
                return None
            item = queue.pop(0)
            context.set_data(QUEUE_KEY, queue)
            dropped_head = item is None
    if not item_id:
        _sync_output(context)
    if dropped_head:
        PrintStyle.warning("message_queue: dropping unusable queued entry")
        return None
    if item is not None:
        if not _send_queued_item(context, item, admission, clear_generation):
            return None
    return item


def send_next(context: "AgentContext") -> bool:
    """Send exactly one usable queued message, dropping unusable heads.

    Returns True only when a message was dispatched. The queue is read once under
    the lock: entries added after this call started are not drained by it, and a
    reset between admission and dispatch aborts instead of admitting a post-reset
    item. At most one message is sent per call, so the drain cannot spin.
    """
    admission = MessageAdmission(context, context.log.guid, None)
    admission.check_current()
    dropped = 0
    item = None
    with _queue_lock:
        if context.log.guid != admission.guid:
            raise RuntimeError("Chat changed before message admission")
        clear_generation = context.get_data(_QUEUE_CLEAR_GENERATION)
        queue = list(context.get_data(QUEUE_KEY) or [])
        while queue:
            candidate = queue.pop(0)
            if _entry_payload(candidate) is not None:
                item = candidate
                break
            dropped += 1
        if dropped or item is not None:
            context.set_data(QUEUE_KEY, queue)
    if dropped or item is not None:
        _sync_output(context)
    if dropped:
        PrintStyle.warning(
            f"message_queue: dropped {dropped} unusable queued entr"
            f"{'y' if dropped == 1 else 'ies'}"
        )
    if item is None:
        return False
    return _send_queued_item(context, item, admission, clear_generation)


def send_all_aggregated(context: "AgentContext") -> int:
    """Aggregate and send all queued messages as one. Returns count of items sent."""
    from agent import UserMessage  # Import here to avoid circular import
    
    if not has_queue(context):
        return 0
    
    # Snapshot under the lock and remove in one step, so a concurrent add cannot
    # be swept into this batch (and so the snapshot is what we put back on
    # failure).
    admission = MessageAdmission(context, context.log.guid, None)
    admission.check_current()
    with _queue_lock:
        if context.log.guid != admission.guid:
            raise RuntimeError("Chat changed before message admission")
        clear_generation = context.get_data(_QUEUE_CLEAR_GENERATION)
        items = list(context.get_data(QUEUE_KEY) or [])
        context.set_data(QUEUE_KEY, [])
    _sync_output(context)
    # `items` is kept exactly as popped (including `None`) so a failed dispatch
    # requeues the batch losslessly and the drop count can report every removed
    # entry. `_entry_payload` treats None as unusable below.
    
    # Combine texts with separator. Only payloads the producer could have written
    # are counted; the items were ALREADY popped, so nothing here may raise.
    texts: list[str] = []
    attachments: list = []
    usable = 0
    for i in items:
        payload = _entry_payload(i)
        if payload is None:
            continue
        usable += 1
        message, cached = payload
        if message:
            texts.append(message)
        # De-duplicate: the same file attached to several queued messages was
        # passed to the model twice (two identical attachments on one turn).
        for a in cached:
            if a not in attachments:
                attachments.append(a)
    text = "\n\n---\n\n".join(texts)

    dropped = len(items) - usable
    if dropped:
        # Warn for every dropped entry, even when the batch also carries usable
        # content. Mixed batches used to drop malformed entries silently.
        PrintStyle.warning(
            f"message_queue: dropped {dropped} unusable queued entr"
            f"{'y' if dropped == 1 else 'ies'}"
        )

    if not text.strip() and not attachments:
        # The items were popped already, so there is nothing to put back. Report
        # zero: the old `len(items)` claimed a batch was sent while no turn ran,
        # surfacing a phantom "sent" for messages nobody received.
        return 0

    message = UserMessage(text, attachments, id=str(uuid.uuid4()))
    _dispatch_queued(context, message, items, " (queued batch)", admission, clear_generation)
    # Report the items that actually produced content. Malformed entries were
    # dropped above and must not appear as phantom sent messages.
    return usable

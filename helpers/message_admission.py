"""Coordinate client retries across chat send entry points."""
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from hashlib import blake2b
from os import urandom
from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent import AgentContext, UserMessage
    from helpers.defer import DeferredTask
    from helpers.log import LogItem


_lock = Lock()
_in_flight: dict[tuple[int, str], set[tuple[str, bytes]]] = {}
_fingerprint_key = urandom(32)


class MessageAdmission:
    def __init__(self, context: "AgentContext", guid: str, fingerprint: bytes | None):
        from helpers.persist_chat import _lifecycle_state

        self.context = context
        self.guid = guid
        self.fingerprint = fingerprint
        self.lifecycle = _lifecycle_state(context.id)
        self.committed = False

    def is_current(self, *, require_idle: bool = True) -> bool:
        from agent import AgentContext

        with AgentContext._contexts_lock:
            return (
                (not require_idle or self.lifecycle.operation is None)
                and AgentContext._contexts.get(self.context.id) is self.context
                and self.context.log.guid == self.guid
            )

    def check_current(self) -> None:
        if not self.is_current():
            raise RuntimeError("Chat changed before message admission")

    def dispatch(
        self, message: "UserMessage", row: "LogItem",
        admit: Callable[["UserMessage"], "DeferredTask"],
    ) -> "DeferredTask":
        message._admission_receipt = self
        try:
            self.check_current()
            task = admit(message)
            if task is None:
                raise RuntimeError("Message admission did not return a task")
            self.committed = True
            return task
        finally:
            del message._admission_receipt
            if self.committed:
                if self.fingerprint is not None:
                    row._message_fingerprint = self.fingerprint
            else:
                # Keep the WebUI's optimistic row identity. A retry updates the
                # same client ID but this failed attempt isn't an accepted send.
                row.update(heading="Message not sent", admission_failed=True)


@contextmanager
def reserve_message(
    context: "AgentContext", message_id: str | None, text: str,
    attachment_names: Iterable[str] = (), *, attachment_refs: Iterable[str] | None = None,
) -> Iterator[MessageAdmission | None]:
    """Yield an admission or None for a matching in-flight/accepted request."""
    log = context.log
    guid = log.guid
    if not message_id:
        admission = MessageAdmission(context, guid, None)
        admission.check_current()
        yield admission
        return

    incoming = str(text or "").strip()
    names = tuple(attachment_names)
    refs = names if attachment_refs is None else tuple(attachment_refs)
    fingerprint = blake2b(
        repr((incoming, refs)).encode("utf-8", "surrogatepass"),
        key=_fingerprint_key,
        digest_size=16,
    ).digest()
    key = str(message_id), fingerprint
    identity = id(context), guid
    with _lock:
        pending = _in_flight.setdefault(identity, set())
        duplicate = key in pending
        if not duplicate:
            pending.add(key)
    if duplicate:
        yield None
        return

    try:
        with log._lock:
            for row in reversed(log.logs):
                if row.type != "user" or str(row.id) != key[0]:
                    continue
                kvps = row.kvps or {}
                if kvps.get("admission_failed"):
                    continue
                previous = getattr(row, "_message_fingerprint", None)
                if previous is not None:
                    duplicate = previous == fingerprint
                else:
                    duplicate = (
                        row.content.strip() == incoming
                        and tuple(kvps.get("attachments") or ()) == names
                    )
                if duplicate:
                    break
        if duplicate:
            yield None
        else:
            admission = MessageAdmission(context, guid, fingerprint)
            admission.check_current()
            yield admission
    finally:
        with _lock:
            pending = _in_flight[identity]
            pending.remove(key)
            if not pending:
                del _in_flight[identity]

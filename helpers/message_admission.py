"""Coordinate client retries across chat send entry points."""
import asyncio
import base64
from collections.abc import AsyncIterator, Callable, Iterable
from concurrent.futures import Future
from contextlib import asynccontextmanager
from hashlib import blake2b
from os import urandom
from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent import AgentContext, UserMessage
    from helpers.defer import DeferredTask
    from helpers.log import LogItem


_lock = Lock()
_in_flight: dict[tuple[int, str], dict[tuple[str, bytes], Future[bool]]] = {}
_fingerprint_key = urandom(32)


class AttachmentConflict(Exception):
    pass


def attachment_digest(streams):
    digest = blake2b(key=_fingerprint_key, digest_size=16)
    for stream in streams:
        item = blake2b(key=_fingerprint_key, digest_size=16)
        position = stream.tell()
        try:
            while chunk := stream.read(65536):
                item.update(chunk)
        finally:
            stream.seek(position)
        digest.update(item.digest())
    return digest.digest()


def encoded_attachment_digest(uploads):
    digest = blake2b(key=_fingerprint_key, digest_size=16)
    if not uploads:
        return None
    for _, encoded in uploads:
        try:
            content = base64.b64decode(encoded)
        except (ValueError, TypeError):
            return None
        item = blake2b(content, key=_fingerprint_key, digest_size=16)
        digest.update(item.digest())
    return digest.digest()


def attachment_conflict_response():
    from helpers.api import Response
    return Response('{"code":"MESSAGE_ATTACHMENT_CONFLICT","message":"Attachments changed. Send again as a new message."}', status=409, mimetype="application/json")


class MessageAdmission:
    def __init__(self, context: "AgentContext", guid: str, fingerprint: bytes | None, content_digest: bytes | None = None):
        from agent import AgentContext
        from helpers.persist_chat import _lifecycle_state

        self.context = context
        self.guid = guid
        self.fingerprint = fingerprint
        self.content_digest = content_digest
        self.lifecycle = _lifecycle_state(context.id)
        with AgentContext._contexts_lock:
            self.generation = self.lifecycle.generation
        self.committed = False

    def is_current(self, *, require_idle: bool = True) -> bool:
        from agent import AgentContext

        with AgentContext._contexts_lock:
            return (
                (not require_idle or (
                    self.lifecycle.operation is None
                    and self.lifecycle.generation == self.generation
                ))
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
                with row.log._lock:
                    if self.fingerprint is not None:
                        row._message_fingerprint = self.fingerprint
                    row._attachment_digest = self.content_digest
                    row._admission_pending = False
            else:
                # Keep the WebUI's optimistic row identity. A retry updates the
                # same client ID but this failed attempt isn't an accepted send.
                row.update(heading="Message not sent", admission_failed=True)


@asynccontextmanager
async def reserve_message(
    context: "AgentContext", message_id: str | None, text: str,
    attachment_names: Iterable[str] = (), *, attachment_refs: Iterable[str] | None = None,
    content_digest: bytes | None = None,
) -> AsyncIterator[MessageAdmission | None]:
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
    admission = MessageAdmission(context, guid, fingerprint, content_digest)
    admission.check_current()
    while True:
        with _lock:
            pending = _in_flight.setdefault(identity, {})
            claim = pending.get(key)
            if claim is None:
                claim = Future()
                pending[key] = claim
                break
        committed = await asyncio.shield(asyncio.wrap_future(claim))
        admission.check_current()
        if committed and content_digest is None:
            yield None
            return

    duplicate = False
    try:
        with log._lock:
            for row in reversed(log.logs):
                if row.type != "user" or str(row.id) != key[0] or getattr(row, "_admission_pending", False):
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
                    previous_content = getattr(row, "_attachment_digest", None)
                    if content_digest is not None and previous_content is not None and content_digest != previous_content:
                        duplicate = False
                        raise AttachmentConflict()
                    break
        if duplicate:
            yield None
        else:
            admission.check_current()
            yield admission
    finally:
        with _lock:
            pending = _in_flight[identity]
            del pending[key]
            if not pending:
                del _in_flight[identity]
        claim.set_result(duplicate or admission.committed)

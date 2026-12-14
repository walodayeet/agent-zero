"""Coordinate client retries across chat send entry points."""
import asyncio
import base64
import hmac
from collections.abc import AsyncIterator, Callable, Iterable
from concurrent.futures import Future
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import blake2b, sha256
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


@dataclass(frozen=True, slots=True)
class DuplicateMessage:
    """A committed duplicate whose attachment bytes could not be verified.

    Emitted by reserve_message only in that case (always with the flag true), so
    callers can keep the existing 200 duplicate response and add an explicit
    unavailability marker without changing stored state or re-uploading bytes.
    """

    attachment_verification_unavailable: bool = False


def attachment_identity(streams):
    """Return (in-process keyed digest, stable content digest) in one read pass.

    The keyed digest authenticates same-process retries with a per-process key.
    The stable digest is an unkeyed sha256 over the attachment bytes only; it is
    never persisted directly -- `MessageAdmission` stores a per-message salted
    HMAC of it so a retry after a process restart can be compared without
    persisting raw content hashes, text hashes, or paths.
    """
    keyed = blake2b(key=_fingerprint_key, digest_size=16)
    stable = sha256()
    for stream in streams:
        item_keyed = blake2b(key=_fingerprint_key, digest_size=16)
        item_stable = sha256()
        position = stream.tell()
        try:
            while chunk := stream.read(65536):
                item_keyed.update(chunk)
                item_stable.update(chunk)
        finally:
            stream.seek(position)
        keyed.update(item_keyed.digest())
        # Fixed-size per-attachment digests keep the concatenation unambiguous.
        stable.update(item_stable.digest())
    return keyed.digest(), stable.digest()


def attachment_digest(streams):
    """Keyed in-process digest; retained for callers of the previous API."""
    return attachment_identity(streams)[0]


def encoded_attachment_identity(uploads):
    """Return (keyed digest, stable digest) for base64-encoded uploads."""
    keyed = blake2b(key=_fingerprint_key, digest_size=16)
    stable = sha256()
    if not uploads:
        return None, None
    for _, encoded in uploads:
        try:
            content = base64.b64decode(encoded)
        except (ValueError, TypeError):
            return None, None
        keyed.update(blake2b(content, key=_fingerprint_key, digest_size=16).digest())
        stable.update(sha256(content).digest())
    return keyed.digest(), stable.digest()


def encoded_attachment_digest(uploads):
    """Keyed in-process digest; retained for callers of the previous API."""
    return encoded_attachment_identity(uploads)[0]


_MAX_PERSISTED_HEX = 128
_MIN_PERSISTED_SALT_BYTES = 8


def salted_attachment_fingerprint(salt: bytes, stable_digest: bytes) -> str:
    return hmac.new(salt, stable_digest, sha256).hexdigest()


def persisted_fingerprint_matches(persisted, stable_digest) -> bool | None:
    """Compare a persisted salted attachment fingerprint.

    Returns None when the persisted value is absent, legacy, or malformed (the
    caller then keeps the previous name/text behaviour), otherwise True/False.
    """
    if not isinstance(persisted, dict) or not isinstance(stable_digest, (bytes, bytearray)):
        return None
    salt_hex = persisted.get("salt")
    expected = persisted.get("fingerprint")
    if not isinstance(salt_hex, str) or not isinstance(expected, str):
        return None
    if (
        len(salt_hex) != 32
        or len(expected) != 64
        or any(char not in "0123456789abcdefABCDEF" for char in salt_hex)
        or any(char not in "0123456789abcdefABCDEF" for char in expected)
    ):
        return None
    try:
        salt = bytes.fromhex(salt_hex)
    except (TypeError, ValueError):
        return None
    if len(salt) != 16:
        return None
    actual = salted_attachment_fingerprint(salt, bytes(stable_digest))
    return hmac.compare_digest(actual, expected.lower())


def attachment_conflict_response():
    from helpers.api import Response
    return Response('{"code":"MESSAGE_ATTACHMENT_CONFLICT","message":"Attachments changed. Send again as a new message."}', status=409, mimetype="application/json")


class MessageAdmission:
    def __init__(
        self,
        context: "AgentContext",
        guid: str,
        fingerprint: bytes | None,
        content_digest: bytes | None = None,
        stable_digest: bytes | None = None,
    ):
        from agent import AgentContext
        from helpers.persist_chat import _lifecycle_state

        self.context = context
        self.guid = guid
        self.fingerprint = fingerprint
        self.content_digest = content_digest
        # Unkeyed attachment-content digest; only a per-message salted HMAC of
        # it is persisted, so a retry after a process restart can still be
        # compared without storing paths, text hashes, or raw content hashes.
        # The salt is stored beside the fingerprint, so this is a correlation-
        # breaking fingerprint, NOT secret-key authentication: an offline guess
        # of low-entropy attachment content remains possible.
        self.stable_digest = stable_digest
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
                    if self.stable_digest is not None:
                        salt = urandom(16)
                        row.attachment_fingerprint = {
                            "salt": salt.hex(),
                            "fingerprint": salted_attachment_fingerprint(
                                salt, self.stable_digest
                            ),
                        }
                    row._admission_pending = False
            else:
                # Keep the WebUI's optimistic row identity. A retry updates the
                # same client ID but this failed attempt isn't an accepted send.
                row.update(heading="Message not sent", admission_failed=True)


@asynccontextmanager
async def reserve_message(
    context: "AgentContext", message_id: str | None, text: str,
    attachment_names: Iterable[str] = (), *, attachment_refs: Iterable[str] | None = None,
    content_digest: bytes | None = None, stable_digest: bytes | None = None,
) -> AsyncIterator[MessageAdmission | DuplicateMessage | None]:
    """Yield an admission, a duplicate marker, or None.

    None is a plain duplicate of a comparable message. DuplicateMessage is a
    duplicate of a committed legacy/malformed row matched by a byte-carrying
    retry whose attachment bytes cannot be compared; callers keep the existing
    200 duplicate response and expose attachment_verification_unavailable.
    """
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
    admission = MessageAdmission(
        context, guid, fingerprint, content_digest, stable_digest
    )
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
    unverifiable = False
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
                    persisted_match = persisted_fingerprint_matches(
                        getattr(row, "attachment_fingerprint", None), stable_digest
                    )
                    if persisted_match is False:
                        duplicate = False
                        raise AttachmentConflict()
                    unverifiable = (
                        content_digest is not None
                        and stable_digest is not None
                        and previous_content is None
                        and persisted_match is None
                    )
                    break
        if duplicate:
            if unverifiable:
                yield DuplicateMessage(attachment_verification_unavailable=True)
            else:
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

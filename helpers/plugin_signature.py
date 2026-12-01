"""Plugin integrity hashes and Ed25519 signatures.

A plugin directory is treated as opaque content: :func:`compute_integrity` hashes
every file inside it (sorted relative paths plus bytes) so two checkouts of the
same plugin share a digest. :func:`sign_plugin` writes ``plugin.sig`` — a small
JSON envelope binding the algorithm, the digest, the signature and the signing
key's fingerprint — and :func:`verify_plugin` re-checks it against a public key.

Trust is intentionally separate from verification: signing keys are private, and
the public keys a machine accepts live in ``usr/state/plugin_keys.json``. Several
entries may exist at once, which is what makes key rotation possible — publish a
new key, re-sign, then drop the old entry with :func:`remove_trusted_key`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from helpers import files

SIG_FILE_NAME = "plugin.sig"
KEYS_FILE = ("usr", "state", "plugin_keys.json")
ALGORITHM = "ed25519"

# Build junk and secrets never participate in the digest. Signatures themselves
# are excluded so writing plugin.sig does not invalidate the hash it records.
EXCLUDED_DIR_NAMES = frozenset({"__pycache__", "node_modules", ".git"})
EXCLUDED_SUFFIXES = (".pyc", ".key", ".sig")

_MISSING_SIG_REASON = "unsigned"


def _excluded_file(relative_path: Path) -> bool:
    if any(part in EXCLUDED_DIR_NAMES for part in relative_path.parts):
        return True
    return relative_path.name.endswith(EXCLUDED_SUFFIXES)


def _iter_files(plugin_dir: str | os.PathLike) -> list[Path]:
    root = Path(plugin_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Plugin directory not found: {plugin_dir}")

    found: list[Path] = []
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in EXCLUDED_DIR_NAMES)
        for filename in filenames:
            path = Path(current) / filename
            relative = path.relative_to(root)
            if _excluded_file(relative):
                continue
            found.append(relative)
    found.sort(key=lambda item: item.as_posix())
    return found


def compute_integrity(plugin_dir: str | os.PathLike) -> str:
    """Return the sha256 hex digest of a plugin directory's content.

    Deterministic: files are walked in sorted relative-path order and each entry
    contributes its path, byte length and bytes, so renaming a file changes the
    digest without relying on filesystem ordering or mtimes.
    """
    root = Path(plugin_dir)
    digest = hashlib.sha256()
    for relative in _iter_files(root):
        data = (root / relative).read_bytes()
        digest.update(relative.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def generate_keypair() -> tuple[bytes, bytes]:
    """Create an Ed25519 keypair as unencrypted PEM bytes."""
    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, public_pem


def _load_private_key(private_pem: bytes | str) -> Ed25519PrivateKey:
    if isinstance(private_pem, str):
        private_pem = private_pem.encode("utf-8")
    key = serialization.load_pem_private_key(private_pem, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("Plugin signing requires an Ed25519 private key.")
    return key


def _load_public_key(public_pem: bytes | str) -> Ed25519PublicKey:
    if isinstance(public_pem, str):
        public_pem = public_pem.encode("utf-8")
    key = serialization.load_pem_public_key(public_pem)
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("Plugin verification requires an Ed25519 public key.")
    return key


def key_fingerprint(public_pem: bytes | str) -> str:
    """Stable identifier for a public key: sha256 over its DER encoding."""
    key = _load_public_key(public_pem)
    der = key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return "sha256:" + hashlib.sha256(der).hexdigest()


def _payload(integrity: str) -> bytes:
    # Signing the algorithm alongside the digest keeps a signature from being
    # reinterpreted under a different scheme later.
    return f"{ALGORITHM}:{integrity}".encode("ascii")


def _sig_path(plugin_dir: str | os.PathLike) -> str:
    return os.path.join(str(plugin_dir), SIG_FILE_NAME)


def read_signature(plugin_dir: str | os.PathLike) -> dict[str, Any] | None:
    """Return the parsed ``plugin.sig`` envelope, or None when absent/unreadable."""
    path = _sig_path(plugin_dir)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def sign_plugin(plugin_dir: str | os.PathLike, private_pem: bytes | str) -> str:
    """Write ``plugin.sig`` for a plugin directory and return its path."""
    key = _load_private_key(private_pem)
    integrity = compute_integrity(plugin_dir)
    signature = key.sign(_payload(integrity))
    envelope = {
        "algorithm": ALGORITHM,
        "integrity": integrity,
        "signature_b64": base64.b64encode(signature).decode("ascii"),
        "signed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "key_fingerprint": key_fingerprint(
            key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        ),
    }
    path = _sig_path(plugin_dir)
    files.write_file(path, json.dumps(envelope, indent=2, sort_keys=True) + "\n")
    return path


def verify_plugin(plugin_dir: str | os.PathLike, public_pem: bytes | str) -> dict:
    """Check a plugin's digest and signature against one public key."""
    envelope = read_signature(plugin_dir)
    if envelope is None:
        return {
            "ok": False,
            "integrity_match": False,
            "signature_valid": False,
            "reason": _MISSING_SIG_REASON,
        }

    if envelope.get("algorithm") != ALGORITHM:
        return {
            "ok": False,
            "integrity_match": False,
            "signature_valid": False,
            "reason": "unsupported_algorithm",
        }

    recorded = str(envelope.get("integrity") or "")
    integrity_match = bool(recorded) and recorded == compute_integrity(plugin_dir)

    try:
        key = _load_public_key(public_pem)
        signature = base64.b64decode(str(envelope.get("signature_b64") or ""), validate=True)
        key.verify(signature, _payload(recorded))
        signature_valid = True
    except (ValueError, InvalidSignature, TypeError):
        signature_valid = False

    if integrity_match and signature_valid:
        reason = "ok"
    elif not integrity_match:
        reason = "integrity_mismatch"
    else:
        reason = "invalid_signature"

    return {
        "ok": integrity_match and signature_valid,
        "integrity_match": integrity_match,
        "signature_valid": signature_valid,
        "reason": reason,
    }


def _keys_path() -> str:
    path = files.get_abs_path(*KEYS_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _read_key_entries() -> list[dict[str, Any]]:
    path = _keys_path()
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    entries = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict) and entry.get("public_pem")]


def _write_key_entries(entries: list[dict[str, Any]]) -> None:
    path = _keys_path()
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump({"keys": entries}, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


def _pem_text(public_pem: bytes | str) -> str:
    text = public_pem.decode("utf-8") if isinstance(public_pem, bytes) else str(public_pem)
    _load_public_key(text)  # validate before trusting the entry
    return text if text.endswith("\n") else text + "\n"


def load_trusted_keys() -> list[bytes]:
    """Trusted public keys as PEM bytes, in stored order."""
    return [str(entry["public_pem"]).encode("utf-8") for entry in _read_key_entries()]


def load_trusted_key_entries() -> list[dict[str, Any]]:
    """Trusted key records: ``{"name", "public_pem", "added_at"}``."""
    return _read_key_entries()


def add_trusted_key(name: str, public_pem: bytes | str) -> None:
    """Add or replace a trusted key entry by name."""
    name = str(name or "").strip()
    if not name:
        raise ValueError("A trusted plugin key needs a name.")
    pem = _pem_text(public_pem)
    entries = [entry for entry in _read_key_entries() if entry.get("name") != name]
    entries.append(
        {
            "name": name,
            "public_pem": pem,
            "added_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    )
    entries.sort(key=lambda entry: str(entry.get("name", "")))
    _write_key_entries(entries)


def remove_trusted_key(name: str) -> bool:
    """Drop a trusted key entry; returns whether one was removed."""
    entries = _read_key_entries()
    remaining = [entry for entry in entries if entry.get("name") != name]
    if len(remaining) == len(entries):
        return False
    _write_key_entries(remaining)
    return True


def verify_with_trusted(plugin_dir: str | os.PathLike) -> dict:
    """Verify a plugin against every trusted key and report the matching one."""
    if read_signature(plugin_dir) is None:
        return {
            "ok": False,
            "integrity_match": False,
            "signature_valid": False,
            "reason": _MISSING_SIG_REASON,
            "key": "",
        }

    entries = _read_key_entries()
    if not entries:
        return {
            "ok": False,
            "integrity_match": False,
            "signature_valid": False,
            "reason": "no_trusted_keys",
            "key": "",
        }

    envelope = read_signature(plugin_dir) or {}
    recorded_fingerprint = str(envelope.get("key_fingerprint") or "")
    failure: dict | None = None
    signing_key_trusted = False
    for entry in entries:
        try:
            matches_signer = bool(recorded_fingerprint) and key_fingerprint(
                entry["public_pem"]
            ) == recorded_fingerprint
        except Exception:
            matches_signer = False
        if matches_signer:
            signing_key_trusted = True
        try:
            result = verify_plugin(plugin_dir, str(entry["public_pem"]).encode("utf-8"))
        except Exception:
            continue
        if result["ok"]:
            return {**result, "key": str(entry.get("name", ""))}
        if failure is None:
            failure = result
        if matches_signer:
            failure = result

    if failure is None:
        failure = {
            "ok": False,
            "integrity_match": False,
            "signature_valid": False,
            "reason": "unverifiable_signature",
        }
    if recorded_fingerprint and not signing_key_trusted:
        failure = {**failure, "reason": "unknown_key"}
    return {**failure, "key": ""}


def enforce_policy(plugin_dir: str | os.PathLike) -> None:
    """Raise when the install policy requires a trusted signature and it fails.

    Opt-in: ``A0_PLUGIN_REQUIRE_SIGNATURE=1``. Unsigned plugins are refused only
    when the operator asked for that; otherwise verification stays advisory.
    """
    import os as _os

    if (_os.environ.get("A0_PLUGIN_REQUIRE_SIGNATURE") or "0").strip() not in {"1", "true", "yes"}:
        return
    result = verify_with_trusted(plugin_dir)
    if not result.get("ok"):
        raise ValueError(
            "Plugin signature required but not verified: "
            f"{result.get('reason', 'unknown')}"
        )

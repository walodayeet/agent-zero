"""Keep pasted credentials out of the transcript.

A user pasting an API key into the composer used to write it verbatim into
`chat.json`, the turn journal, and every state push. Both chat.json and the
journal are exported and shared, so a pasted key leaked by design.

The message is rewritten before it is logged: the secret value is written to a
file only the agent's shell can read (0600), and the transcript keeps the *path*.
The agent still uses the credential -- `curl -H "Authorization: Bearer $(cat
PATH)"` works -- but a bare `cat PATH` comes back masked, because the value is
also registered as ephemeral so `SecretsManager.mask_values` redacts it on the
way out.

Deliberately conservative detection: a false positive rewrites a message the
user wrote, so only high-confidence shapes are lifted out.
"""

from __future__ import annotations

import os
import re
import stat
import threading
import time
import uuid
from typing import Dict, List, Tuple

from helpers import files

# Pasted secrets live outside every served directory: `webui`, plugin `webui`,
# and extension asset dirs are the only things ui_server will send.
_SECRET_DIR = "usr/tmp/secrets"
# A pasted key the agent never got to use is still a liability on disk.
_MAX_AGE_SECONDS = 24 * 60 * 60

# (pattern, alias) -- alias is what the transcript shows instead of the value.
# Reuses the provider shapes the redactor already trusts.
_PATTERNS: List[Tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?<![A-Za-z0-9_])sk-[A-Za-z0-9_\-]{16,}(?![A-Za-z0-9_])"), "API_KEY"),
    (re.compile(r"(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{20,}(?![A-Za-z0-9_])"), "GITHUB_TOKEN"),
    (re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}(?![A-Za-z0-9_])"), "GITHUB_TOKEN"),
    (re.compile(r"(?<![A-Za-z0-9_])xox[baprs]-[A-Za-z0-9\-]{10,}(?![A-Za-z0-9_])"), "SLACK_TOKEN"),
    (re.compile(r"(?<![A-Za-z0-9_])AKIA[0-9A-Z]{16}(?![A-Za-z0-9_])"), "AWS_ACCESS_KEY"),
    (re.compile(r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_\-]{30,}(?![A-Za-z0-9_])"), "GOOGLE_API_KEY"),
    (re.compile(r"(?<![A-Za-z0-9_])hvs\.[A-Za-z0-9_\-]{16,}(?![A-Za-z0-9_])"), "VAULT_TOKEN"),
    (re.compile(r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"), "JWT"),
]

# `OPENAI_API_KEY=sk-...` / `TOKEN: abc123...` -- the key name is the alias so the
# agent knows what it was handed. The value must look like a token, not prose.
_NAMED = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"([A-Za-z][A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD|CREDENTIAL)[A-Za-z0-9_]*)"
    r"\s*[=:]\s*"
    r"(\S{16,})"
)

# Long opaque strings that match no known shape. Requires mixed character classes
# so an ordinary long word, path, or base64 blob of prose is not lifted.
_OPAQUE = re.compile(r"(?<![A-Za-z0-9_/+=\-])([A-Za-z0-9_\-+/=]{32,})(?![A-Za-z0-9_/+=\-])")

# Digest/id shapes that are NEVER credentials: UUIDs and pure hex (git SHAs,
# sha256 sums, checksums). `0F151770-5DBB-4AB5-A3AF-1C7364F165DF` is this install's
# chat-id format and satisfied the opaque heuristic, so pasting a chat id rewrote
# the message and masked the id forever after.
_HEX_OR_UUID = re.compile(
    r"^(?:[0-9a-fA-F]{32,}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)

_ephemeral_lock = threading.Lock()
# value -> (display alias, absolute file path). Process-wide: a value pasted in
# one chat must stay masked in the next one too. The path is what lets a reset
# deregister exactly the entries whose files it just deleted.
_ephemeral_values: Dict[str, Tuple[str, str]] = {}


def _looks_like_token(value: str) -> bool:
    if len(value) < 24:
        return False
    has_upper = any(c.isupper() for c in value)
    has_lower = any(c.islower() for c in value)
    has_digit = any(c.isdigit() for c in value)
    # An absolute path or a URL is not a credential.
    if value.startswith(("/", "http://", "https://", "file://")):
        return False
    return sum((has_upper, has_lower, has_digit)) >= 2


# Process-wide and unbounded would be a leak: `mask_ephemeral` walks the list on
# every log line, which is the per-line cost already measured as a problem at 40
# stored secrets. Pastes are short-lived, so a small cap is generous.
_EPHEMERAL_LIMIT = 32


def register_ephemeral_secret(value: str, alias: str, path: str = "") -> None:
    """Make `value` mask itself in every later log line, without persisting it."""
    if not value or len(value.strip()) < 8:
        return
    with _ephemeral_lock:
        _ephemeral_values[value] = (alias, str(path or ""))
        while len(_ephemeral_values) > _EPHEMERAL_LIMIT:
            _ephemeral_values.pop(next(iter(_ephemeral_values)))


def deregister_ephemeral_for_paths(paths: "Sequence[str]") -> int:
    """Drop registry entries backed by any of `paths`.

    Without this a reset deleted the file but the value kept masking itself in
    every later log line for the life of the process.
    """
    wanted = {os.path.realpath(p) for p in paths if p}
    if not wanted:
        return 0
    removed = 0
    with _ephemeral_lock:
        for value, (_alias, file_path) in list(_ephemeral_values.items()):
            if file_path and os.path.realpath(file_path) in wanted:
                _ephemeral_values.pop(value, None)
                removed += 1
    return removed


def ephemeral_snapshot() -> Dict[str, str]:
    """{alias: value} for the streaming filter, which masks by value."""
    with _ephemeral_lock:
        return {alias: value for value, (alias, _path) in _ephemeral_values.items()}


def mask_ephemeral(text: str) -> str:
    """Redact outstanding pasted secrets. Called from SecretsManager.mask_values."""
    if not text:
        return text
    with _ephemeral_lock:
        pairs = [(value, alias) for value, (alias, _p) in _ephemeral_values.items()]
    for value, alias in sorted(pairs, key=lambda kv: len(kv[0]), reverse=True):
        if value in text:
            # Canonical single-delimiter form, matching `ALIAS_PATTERN`
            # (`§§secret(KEY)`). The doubled trailing `§§` this used to emit left
            # a stray `§§` after `replace_placeholders` substituted the inner call.
            text = text.replace(value, f"§§secret({alias})")
    return text


def _secret_dir_abs() -> str:
    path = files.get_abs_path(_SECRET_DIR)
    os.makedirs(path, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _context_dir(context_id: str) -> str:
    """Per-chat subdirectory, so one chat's reset cannot delete another's paste.

    `AgentContext.reset()` runs for parallel tool worker contexts
    (`helpers/parallel_tools.py` `_remove_context`) and for scheduler/terminate
    cleanup, so a global wipe deleted the file the running turn was about to read.
    """
    safe = re.sub(r"[^A-Za-z0-9_-]", "", str(context_id or ""))[:64]
    if not safe:
        return _secret_dir_abs()
    path = os.path.join(_secret_dir_abs(), safe)
    os.makedirs(path, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _write_secret_file(value: str, alias: str, context_id: str = "") -> str:
    directory = _context_dir(context_id)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    # Two pastes in the same second from the same process collided on O_EXCL and
    # the error was swallowed, leaving the value in the transcript. A random
    # suffix makes the name unique without giving up O_EXCL.
    suffix = uuid.uuid4().hex[:8]
    name = f"{alias.lower()}-{stamp}-{os.getpid()}-{suffix}.txt"
    path = os.path.join(directory, name)
    # O_CREAT|O_EXCL with 0600: the file is never readable by another user, and
    # there is no window where it exists with looser permissions.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    try:
        os.write(fd, value.encode("utf-8"))
    finally:
        os.close(fd)
    return path


def _sweep_old_files() -> None:
    """Remove pasted secrets older than the retention window."""
    try:
        directory = files.get_abs_path(_SECRET_DIR)
        if not os.path.isdir(directory):
            return
        cutoff = time.time() - _MAX_AGE_SECONDS
        expired: List[str] = []
        # Pastes live one level down (`usr/tmp/secrets/<context_id>/`), so a
        # root-only scan reached no file at all and the 24 h retention never ran.
        for dirpath, dirnames, names in os.walk(directory, topdown=False):
            for name in names:
                path = os.path.join(dirpath, name)
                try:
                    if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                        os.remove(path)
                        expired.append(path)
                except OSError:
                    continue
            if dirpath != directory:
                try:
                    os.rmdir(dirpath)  # only succeeds when now empty
                except OSError:
                    pass
        # A swept file must stop masking itself too: otherwise the value redacts
        # unrelated output process-wide, holds one of the 32 registry slots, and
        # eventually evicts a NEWER paste (the cap pops insertion order).
        deregister_ephemeral_for_paths(expired)
    except Exception:
        pass


def _find_spans(text: str) -> List[Tuple[int, int, str]]:
    """(start, end, alias) for every high-confidence secret in `text`."""
    spans: List[Tuple[int, int, str]] = []
    taken: List[Tuple[int, int]] = []

    def overlaps(start: int, end: int) -> bool:
        return any(start < e and end > s for s, e in taken)

    # `KEY_NAME=value` first: the key name tells the agent what it was handed,
    # and a generic provider alias would throw that away.
    for match in _NAMED.finditer(text):
        if overlaps(*match.span(2)):
            continue
        spans.append((match.span(2)[0], match.span(2)[1], match.group(1).upper()))
        taken.append(match.span(2))

    for pattern, alias in _PATTERNS:
        for match in pattern.finditer(text):
            span = match.span(1) if match.groups() else match.span()
            if overlaps(*span):
                continue
            spans.append((span[0], span[1], alias))
            taken.append(span)

    for match in _OPAQUE.finditer(text):
        if overlaps(*match.span(1)):
            continue
        candidate = match.group(1)
        if _HEX_OR_UUID.match(candidate):
            continue
        if not _looks_like_token(candidate):
            continue
        spans.append((match.span(1)[0], match.span(1)[1], "SECRET"))
        taken.append(match.span(1))

    spans.sort(key=lambda item: item[0])
    return spans


def stash_pasted_secrets(
    text: str, context_id: str = ""
) -> Tuple[str, List[Tuple[str, str]]]:
    """Rewrite `text`, replacing each pasted secret with a file reference.

    Returns the rewritten message and `[(path, alias)]` for what was stored.
    `context_id` scopes the file to one chat so its reset cannot delete another
    chat's live paste.
    """
    if not text or not isinstance(text, str):
        return text, []

    spans = _find_spans(text)
    if not spans:
        return text, []

    _sweep_old_files()

    out: List[str] = []
    stored: List[Tuple[str, str]] = []
    cursor = 0
    for start, end, alias in spans:
        if start < cursor:
            continue
        value = text[start:end]
        try:
            path = _write_secret_file(value, alias, context_id)
        except OSError as exc:
            # `continue` here would put the plaintext back in the transcript
            # silently -- the exact failure this module exists to prevent. Mask it
            # in place instead: the user keeps a usable message, the value is not
            # logged, and the failure is loud.
            from helpers.print_style import PrintStyle

            PrintStyle.error(f"secret_paste: could not store {alias}: {exc}")
            out.append(text[cursor:start])
            out.append(f"[secret {alias} NOT stored: file write failed]")
            cursor = end
            continue
        register_ephemeral_secret(value, alias, path)
        # Absolute, because the agent's shell cwd is `usr/workdir`, not the
        # install root: a relative `usr/tmp/...` resolved to
        # `usr/workdir/usr/tmp/...` and the `cat` failed.
        out.append(text[cursor:start])
        out.append(f"[secret {alias} stored in file: {path} -- read it with `cat {path}`]")
        cursor = end
        stored.append((path, alias))
    out.append(text[cursor:])
    return "".join(out), stored


def cleanup_pasted_secrets(context_id: str = "") -> int:
    """Remove stored pastes for ONE chat, or all of them when `context_id` is empty.

    Callers on the reset path must pass the id: `AgentContext.reset()` also runs
    for parallel tool workers and scheduler cleanup, and wiping the whole
    directory there deleted the paste the running turn was about to read.
    """
    removed = 0
    deleted: List[str] = []
    try:
        root = files.get_abs_path(_SECRET_DIR)
        if not os.path.isdir(root):
            return 0
        safe = re.sub(r"[^A-Za-z0-9_-]", "", str(context_id or ""))[:64]
        targets = [os.path.join(root, safe)] if safe else [root]
        for target in targets:
            if not os.path.isdir(target):
                continue
            # Per-chat pastes live one level down, so a whole-directory clear has
            # to descend as well as sweep the root.
            walk = os.walk(target) if not safe else [(target, [], os.listdir(target))]
            for _dirpath, _dirnames, names in walk:
                for name in names:
                    path = os.path.join(_dirpath, name)
                    try:
                        if os.path.isfile(path):
                            os.remove(path)
                            deleted.append(path)
                            removed += 1
                    except OSError:
                        continue
            if safe:
                try:
                    os.rmdir(target)
                except OSError:
                    pass
    except Exception:
        pass
    # A deleted file must stop masking itself, or the value redacts unrelated
    # output for the rest of the process.
    deregister_ephemeral_for_paths(deleted)
    return removed

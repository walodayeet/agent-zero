# secret_paste.py DOX

## Purpose

- Own the `secret_paste.py` helper module.
- This module keeps credentials pasted into the composer out of `chat.json`, the turn journal, and state pushes by moving each value into a private file and leaving its path in the transcript.
- Keep this file-level DOX profile synchronized with `secret_paste.py` because this directory is intentionally flat.

## Ownership

- `secret_paste.py` owns the runtime implementation.
- `secret_paste.py.dox.md` owns durable notes about responsibilities, contracts, side effects, and verification for that implementation.
- Top-level functions:
- `stash_pasted_secrets(text, context_id: str=...) -> tuple[str, list[tuple[str, str]]]`
- `cleanup_pasted_secrets(context_id: str=...) -> int`
- `register_ephemeral_secret(value: str, alias: str, path: str=...) -> None`
- `deregister_ephemeral_for_paths(paths) -> int`
- `ephemeral_snapshot() -> Dict[str, str]`
- `mask_ephemeral(text: str) -> str`
- Notable constants/configuration names: `_SECRET_DIR`, `_MAX_AGE_SECONDS`, `_EPHEMERAL_LIMIT`, `_PATTERNS`, `_NAMED`, `_OPAQUE`, `_HEX_OR_UUID`.

## Runtime Contracts

- Detection is deliberately conservative: `KEY_NAME=value`, provider key shapes, and long opaque strings with mixed character classes. UUIDs and pure hex digests are NEVER treated as credentials, because a chat id satisfied the opaque heuristic and pasting one rewrote the message and masked the id forever after.
- A stored value lives at `usr/tmp/secrets/<context_id>/` with mode 0600 in a 0700 directory, outside every served directory (`webui`, plugin `webui`, extension assets). Filenames carry a random suffix so two pastes in the same second cannot collide on `O_EXCL` and silently leave plaintext behind.
- The transcript keeps an ABSOLUTE path: the agent shell runs in `usr/workdir`, so a relative `usr/tmp/...` resolved to `usr/workdir/usr/tmp/...` and the suggested `cat` failed.
- Per-chat scoping is mandatory: `AgentContext.reset()` also runs for parallel tool workers and scheduler cleanup, so a global wipe deleted the paste the running turn was about to read. `cleanup_pasted_secrets()` with no id remains an explicit operator-wide clear.
- Registered values mask themselves process-wide: `mask_ephemeral` is called from `SecretsManager.mask_values` and `ephemeral_snapshot` feeds `create_streaming_filter`, so a bare `cat` of the stored file does not leak the value. Deletion or expiry must deregister, otherwise the value redacts unrelated output forever and evicts newer pastes.
- The registry is bounded (`_EPHEMERAL_LIMIT`) because `mask_ephemeral` walks it on every log line.
- A failed file write masks the value in place and reports loudly; it must never fall back to leaving plaintext in the transcript.
- Observed side-effect areas: filesystem reads, filesystem writes, filesystem deletion, file permissions, process-wide masking registry.
- Imported dependency areas include: `helpers`, `helpers.files`, `os`, `re`, `stat`, `threading`, `time`, `uuid`, `typing`.

## Key Concepts

- Important called helpers/classes observed in the source: `os.open`, `os.write`, `os.chmod`, `os.walk`, `os.path.realpath`, `files.get_abs_path`, `re.finditer`, `_looks_like_token`, `register_ephemeral_secret`, `deregister_ephemeral_for_paths`, `PrintStyle.error`.
- Keep request/response, tool, or helper semantics documented here at the same time as source changes.

## Work Guidance

- Add a detection shape only when it cannot match ordinary prose, paths, URLs, or digests; a false positive rewrites what the user wrote.
- Keep storage outside every served directory and owner-only; never widen permissions for convenience.
- Callers that persist user text before the turn (`api/message.py`, the message queue) must redact first.

## Verification

- `tests/test_secret_paste.py` covers stash/rewrite, 0600/0700 modes, alias naming, conservative non-matches, same-second collision, ephemeral masking in text and streaming, per-chat reset isolation, whole-directory clear, retention sweep into per-chat subdirs, deregistration on cleanup and on sweep, and the bounded registry.
- The queue-path test is `xfail(strict=True)` on this tree: `helpers/message_queue.py add()` does not call the stash yet.
- Related tests observed by source search:
  - `tests/test_secret_paste.py`
  - `tests/test_secrets.py`

## Child DOX Index

No child DOX files.

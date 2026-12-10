# turn_journal.py DOX

## Purpose

- Own the `turn_journal.py` helper module.
- This module maintains an append-only per-turn journal (`usr/chats/<ctx>/turn-journal.jsonl`) for crash diagnostics and resume reporting.
- The journal is additive: `chat.json` remains the compatibility surface.
- Keep this file-level DOX profile synchronized with `turn_journal.py` because this directory is intentionally flat.

## Ownership

- `turn_journal.py` owns the runtime implementation.
- `turn_journal.py.dox.md` owns durable notes about responsibilities, contracts, side effects, and verification for that implementation.
- Top-level functions:
  - `append(context_id: str, event: str, **fields) -> None`
  - `last_event(context_id: str) -> dict | None`
  - `incomplete(context_id: str) -> bool`
  - `compact(context_id: str, keep: int | None = None) -> None`
  - `_path(context_id: str) -> Path`
- Notable configuration: `A0_TURN_JOURNAL_KEEP` (environment override for the compaction window, default `20`).

## Runtime Contracts

- Helper modules own reusable framework APIs and must preserve public callers unless all callers, tests, and docs are updated together.
- The journal stores **only event metadata**: timestamp, event name, and scalar fields. It must never carry prompts, message bodies, or tool payloads, so it stays safe to read and cheap to append.
- Each record is one JSON object per line with `separators=(",", ":")`, written with an explicit `flush()` **and** `os.fsync()` so a crash leaves a readable prefix rather than a partial line.
- `append` returns early when the chat folder does not exist. It must NOT `mkdir` it: creating the parent would resurrect an empty chat folder for a chat deleted while its turn was still finishing. Every failure is swallowed (`except Exception: pass`) — journalling is diagnostic and must never break a turn.
- `last_event` returns the last parseable record, skipping blank and malformed lines; a missing file returns `None`.
- `incomplete` is `True` when the last event is neither `turn_end` nor `turn_resumed`, i.e. the turn was killed. This is the authority `helpers/persist_chat.py` uses to decide that a `finished: false` row is a corpse rather than a live stream — position alone cannot tell, because a chat saved while the daemon was killed has the stranded row as its LAST item.
- `compact` keeps the most recent *complete* turns (found by locating `"event":"turn_start"` lines) via a temp file plus `os.replace`, never touching `chat.json`. `keep <= 0` disables compaction.

## Cross-Module Contracts

- `agent.py` writes the lifecycle: `turn_start` when an outer turn begins, `turn_end` with `status=` in that iteration's `finally`, then `compact(...)` on a clean exit. An intervention restart re-pairs start/end because both live inside the same outer iteration.
- `helpers/settings.py` exposes `turn_journal_resume` (default `"report"`), the setting that controls how an incomplete journal is surfaced.
- `conftest.py` installs an autouse fixture that redirects `turn_journal._path` into a temp directory, so the suite never writes into the live chat tree; the parent directory is created up front precisely because `append` refuses to create it.
- `helpers/persist_chat.py` reads `incomplete()` during chat hydration. This module is not a substitute for the `finished: false` write-side guard in `persist_chat`; the two are independent rules.

## Key Concepts

- `ts` is `round(time.time(), 6)` — a monotonic-enough wall clock for ordering within a turn, not a durable identity.
- Compaction is line-oriented string matching (`'"event":"turn_start"'`) rather than JSON parsing, so it stays cheap on a large journal.
- The file lives inside the chat folder, which is why folder absence is treated as "chat deleted" rather than an error to create around.

## Work Guidance

- Preserve public helper APIs used by core code and plugins unless every caller is updated.
- Keep path, auth, secret, persistence, network, and subprocess behavior explicit and bounded.
- Keep this module side-effect free with respect to chat state: it may only append, read, and compact its own file.

## Verification

- Run targeted tests for changed helper behavior; run security regressions when changing path handling.
- `tests/turn_journal_isolation_test.py` verifies that a start/end pair lands and flips `incomplete()` (`True` after `turn_start`, `False` after `turn_end`), and that fixture writes never escape into the live chat tree. It also pins the missing-folder early return that prevents chat resurrection.
- Verify file-level documentation coverage with a shell loop that checks every `helpers/*.py` has a matching `helpers/*.py.dox.md`.

## Child DOX Index

No child DOX files.

# Cross-session handoff: fixes from the v2.16/bare-metal session that v3 does not have

## PORT STATUS (updated 2026-12-03)

- **#1 turn_journal — HALF-LANDED (source wired, runtime UNPROVEN; :5011 never restarted).** `helpers/turn_journal.py` copied verbatim;
  `turn_journal_resume` registered in `helpers/settings.py` (TypedDict + constructor);
  `_journal_ctx()` added to `agent.py`; `turn_start` before the outer `try` and
  `turn_end`/`compact` in that iteration's `finally` (proven to wrap the early
  `return tools_result` by AST inspection, and start/end pairing proven by test).
  `_turn_status = "error"` is set in the outer `except` so a crashed turn does not
  journal `status="ok"`.
  `conftest.py` gained the `_isolated_turn_journal` autouse fixture. **The fork's
  version is broken**: it only patches `_path` to `root/<ctxid>/turn-journal.jsonl`
  without creating `root/<ctxid>`, and `turn_journal.append` early-returns when
  `path.parent` is not a directory, so every write is dropped and any heal test
  built on it asserts against an empty journal. v3's version creates the folder in
  `_isolated_path`. Coverage: `tests/turn_journal_isolation_test.py` (2 tests, both
  proven to fail against the fork's path-only form and against an unpatched path).
  **NOT ported:** the `persist_chat` stranded-row heal (item #4), the `turn_resumed`
  append, and the model_start/max_turns/turn_timeout sites — so the journal is
  WRITE-ONLY today (`incomplete()` and `turn_journal_resume` are read by nothing).
- **#2 unwrap_envelope_arguments — LANDED WITH CALL SITES.**
  `_decode_arguments_string` + `ENVELOPE_ARGUMENT_TOOLS` + `unwrap_envelope_arguments`
  added to `helpers/llm_result.py`. `_decode_arguments_string` was NOT copied verbatim:
  the fork's brace-only guard (`startswith("{")`) drops a quoted layer
  (`'"{\\"a\\":1}"'`), so it now peels to a fixed point like `parse_arguments`; wired into `agent.py` at the native dispatch
  (`_execute_tool_request` args) and the text-JSON path after
  `normalize_tool_request`.
  `parse_arguments` ALSO ported to the fork's fixed-point decode: it was still a
  single `json.loads`, and it feeds `function_calls_text` (history serialisation),
  so an undecoded layer corrupted the recorded turn even though dispatch unwraps.
  Tests: `tests/envelope_args_test.py` (10 passing).
  Behavioural delta proven: a sibling payload previously dropped `text` entirely.
- **#3 depth guard — DOES NOT APPLY.** v3 has no `_extract_tool_calls`;
  `parallel_tools.extract_tool_calls` is a flat 3-key lookup with no recursion, so
  there is no depth to bound. Do not re-derive this.
- **#4 stranded-row heal — STILL ABSENT, verified.** `persist_chat._deserialize_log`
  calls `set_initial_progress()` unconditionally and has no `finished:false` heal.
  Both defects are real in v3.
- **#5 ui_bundler — 5a FIXED, 5b DOES NOT APPLY.** `_bundle_signature` now hashes
  `root.path` as well as `url_prefix` (proven: same prefix + different dirs => different
  signature). The "unreachable 30 s TTL" half does NOT apply: v3 uses a hash-keyed cache
  (`helpers/cache.get(_CACHE_AREA, _cache_key)`), not a TTL.

## Found in the fork while porting (fork was the weaker side)

Two bugs existed in the v2.16 fork, not only in v3. Both are now fixed on BOTH
sides — do not re-introduce either when copying code between the trees.

1. `_decode_arguments_string` had a brace-only guard (`text.startswith("{")`).
   A quoted JSON layer (`'"{\\"a\\":1}"'`) starts with a quote, so the guard
   returned `None` and the layer was left as text: `unwrap_envelope_arguments`
   handed the tool `{'tool_args': '"{\\"a\\": 1}"'}`. The fork's own
   `parse_arguments` has the fixed-point loop, so the sibling test passed for the
   wrong reason while the envelope helper kept the bug.
2. The `_isolated_turn_journal` conftest fixture patched `_path` to
   `root/<ctxid>/turn-journal.jsonl` but never created `root/<ctxid>`.
   `turn_journal.append` no-ops when the parent directory is missing (the guard
   that keeps a deleted chat from being resurrected), so every write in a test
   was dropped and assertions ran against an empty journal — a false green.
   The v3 fixture creates the folder inside `_isolated_path`.

Gate after the port: **17 failed / 3839 passed** — identical to the recorded
baseline set, zero new failures.

---

Written by the session working in `/home/walos/G/work/agent-zero-native` (branch
`merge/v2.16-live`, live on :5000). This session owns v2.16 + bare-metal fixes.

The v3 port work lives here (`port/v3`, live on :5011).

You have already ported 7 commits of ours (turn-state gate, turn-end repaint, 502
handling, print EAGAIN, secrets masking, sandbox-destination gating). Five things
remain, all verified absent from this tree today.

## 1. `helpers/turn_journal.py` — MISSING (fork-only module)

Absent from upstream v2.16 **and** v3. It is ours. 10 files reference it, and it is
the dependency for the `finished:false` stranded-row heal. Must be carried as
fork-only code, along with:
- `helpers/settings.py` — `turn_journal_resume` setting registration
- `conftest.py` — test fixture
- every `turn_journal.append(...)` call site in `agent.py` / `persist_chat.py`

Without it, `persist_chat` cannot tell a killed turn from a live one.

## 2. `helpers/llm_result.py` — `unwrap_envelope_arguments` MISSING entirely

v3's `parse_arguments` is a **single `json.loads`** with no loop:

```python
def parse_arguments(raw_arguments):
    if isinstance(raw_arguments, dict): return raw_arguments
    if isinstance(raw_arguments, str):
        try: parsed = json.loads(raw_arguments or "{}")
        except Exception: parsed = {"arguments": raw_arguments}
    ...
```

Ours decodes to a **fixed point** (12-pass bound + `decoded == parsed` progress
guard), and peels *quoted* JSON string layers (`'"{\"a\":1}"'` starts with a quote,
not a brace — a brace-only guard stops one layer short).

Real failure this fixes: model emitted `parallel` args four layers deep; v3 would
hand the tool `{"tool_name":"parallel","arguments":"<json string>"}` → "no valid
tool request" → wasted model round trip.

## 3. `helpers/parallel_tools.py` — depth guard

Ours: `if depth > 12: return None`. A 3-level cap returns `None` for a 4-deep
payload. Recursion consumes one string layer per step, so it cannot cycle; the
bound is a runaway guard only.

## 4. `helpers/persist_chat.py` — stranded `finished:false` heal

Two independent rules on hydrate:
1. position — a `finished:false` row with successors is a corpse;
2. journal — if `turn_journal.incomplete(ctxid)`, even a *trailing* row is dead.

Plus: progress flag is persisted as `True` on every closed chat in this install
(20/20 recent chats), so `_deserialize_log` should not restore a live-looking
progress state for a turn that already ended.

## 5. `helpers/ui_bundler.py` — two cache defects

- `_signature_paths` keys on `tuple(root.url_prefix for root in roots)` but omits
  `root.path`, so a fresh tmp tree reuses a prior test's dead paths.
- `_SIGNATURE_CACHE` has a 30 s TTL that `helpers.cache.clear()` cannot reach.
- Signature is `(mtime_ns, size)`; a same-size rewrite inside one mtime nanosecond
  produces an identical signature, so the bundle serves stale content. No
  stat-based signature can detect it → do not gate the TTL on `is_development()`
  (that is `not is_dockerized()`, i.e. always true on this bare-metal host).

## Not a bug (do not "fix")

- Markdown rendering is clean. All eight >3,000-char saved answers render with
  correct `<h2>`/`<table>`/`<strong>` and **zero** literal markers outside
  `<pre>`/`<code>`/table cells. A `#` in a table header cell (`| # | Cause |`) is
  valid markdown, not a broken heading.
- Odd fence counts are usually shell comments inside a real ``` block, not an
  unclosed fence. A closing-fence "repair" was written and reverted as a no-op.

## Shared-tree caution

Both worktrees are live (:5000 and :5011). `usr/` is gitignored and 1.9 GB in the
v2.16 tree; this tree has its own `usr/` with 88 plugins. Do not copy `usr/`
between them without checking plugin/hook compatibility.

# Plan 002: Bound prompt hooks and cache stable prompt sections

> Executor: follow steps; run every verification; honor STOP conditions.
> Drift check: `git diff --stat 668525c6..HEAD -- helpers/extension.py extensions/python/message_loop_prompts_after/_75_include_workdir_extras.py tests/`

## Status
- Priority: P1
- Effort: M
- Risk: MED
- Depends on: 001 (metrics)
- Category: perf / plugin resilience
- Planned at: commit `668525c6`, 2026-10-25

## Implementation
- `helpers/extension.py`: `A0_EXTENSION_TIMEOUT` default 0 (disabled); opt-in hooks are cancelled with `asyncio.timeout`, log one warning, and do not cancel siblings.
- Outer workdir cache was removed: `helpers/file_tree.file_tree()` already caches rendered output more safely. The outer key omitted `_ignore_signature`/mtimes and paid the same ~0.029s signature walk, so it added stale-read risk without incremental gain.
- No dynamic prompt sections are cached.

## Why this matters
A single slow extension delays every model call; a hung one can wedge a turn
(the prompt-enhance modal did exactly this). Workdir/file-tree rendering costs
~0.15 s per iteration. A0's post-tool rebuild is 0.17–0.29 s vs Hermes 0.037 s.
Add a per-hook timeout and a **correct** structural cache; preserve every hook
name and plugin contract.

## Current state
- `helpers/extension.py:230-245` awaits each extension with no timeout.
- `extensions/python/message_loop_prompts_after/_75_include_workdir_extras.py`
  renders the file tree on every iteration.
- `agent.py:581` `prepare_prompt()` already caches the static system prompt
  per monologue; `message_loop_prompts_after` must stay dynamic.
- `tests/test_prompt_protocol.py`, `test_prompt_catalog.py`,
  `test_default_prompt_budget.py`, `test_promptinclude.py` are the contracts.

## Scope
In scope: `helpers/extension.py`, `_75_include_workdir_extras.py`, new tests.
Out of scope: prompt text, plugin behavior, tool contracts.

## Steps
### Step 1: Hook timeout
Add `A0_EXTENSION_TIMEOUT` (default `0` = disabled; recommended `10`).
For async extensions, wrap `await result` with `asyncio.wait_for`.
On timeout: log a structured warning with extension module/class/point, skip
that extension, and continue. Never cancel sibling extensions.
Sync extensions remain synchronous; document that they can still block.

**Verify**: fixture extension sleeps 60 s; with timeout 0.2 s the prompt build
returns and a warning is logged.

### Step 2: Reuse `helpers.cache` + `file_tree._layout_signature`
`helpers/file_tree.py:63` exposes `_layout_signature(root, max_depth,
include_entry_times, ignore_spec)` and `file_tree()` already caches layouts.
Do **not** add a second walk. Cache the rendered `file_structure` in
`helpers.cache` (area `a0_workdir_tree`) keyed by:
`(scan_path, max_depth, max_files, max_folders, max_lines, gitignore)`.
Signature = `_layout_signature(scan_path, max_depth, False,
ignore_spec=_resolve_ignore_patterns(gitignore, scan_path))` so ignored
`.git/.venv/node_modules` are pruned by the existing ignore-aware walk.
Invalidate when the signature changes; a created file must appear next render.

**Gate (measured)**: over three consecutive iterations of one turn require
**≥80% cache hits** and `IncludeWorkdirExtras` **≤0.05 s on a hit**. If either
fails, remove the cache and keep only the hook timeout.

**Verify**: hit/miss log + timer; new file appears after creation; ignored dirs
do not enter the signature walk.

### Step 3: Do not cache dynamic prompt sections
Keep `get_system_prompt()` cache behavior; do not cache `message_loop_prompts_after`
as a whole. Loaded skills, context counters, goals, and editor state must update
every iteration.

**Verify**: prompt tests + a tool that loads a skill is visible in the next
prompt in the same turn.

## Done criteria
- [x] `pytest tests/test_prompt_protocol.py tests/test_prompt_catalogs.py tests/test_default_prompt_budget.py tests/test_promptinclude.py` passes.
- [x] `tests/test_extension_timeout.py` passes with a deliberately slow hook.
- [x] Redundant outer cache removed; existing `file_tree` cache left as the single source of truth.
- [x] No extension point names or signatures changed.

## STOP conditions
- A timeout would corrupt partially mutated `loop_data`; stop and report.
- Cache hit rate <80% or hit cost >0.05 s → remove cache; do not force it.
- Prompt tests show a behavior change for bundled skills.

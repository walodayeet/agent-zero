# prompt_cache.py DOX

## Purpose

- Own the `prompt_cache.py` helper module.
- This module fingerprints the *inputs* of the system-prompt build so an agent keeps its rendered prompt across model calls within a turn, instead of rebuilding it on every iteration.
- Keep this file-level DOX profile synchronized with `prompt_cache.py` because this directory is intentionally flat.

## Ownership

- `prompt_cache.py` owns the runtime implementation.
- `prompt_cache.py.dox.md` owns durable notes about responsibilities, contracts, side effects, and verification for that implementation.
- Module-level state: `_LOCK` (threading lock), `_EPOCH` (global invalidation counter), `_SKILL_ROOTS_CACHE`.
- Top-level functions:
  - `bump_epoch() -> None`
  - `fingerprint(agent) -> str`
  - `_fingerprint_uncached(agent) -> str`
  - `_stats(paths) -> list[tuple[str, int, int]]`
  - `_walk_files(root, suffix, *, max_depth=4, limit=200) -> list[str]`
  - `_md_files(dirs) -> list[str]`
  - `_context_digest(agent) -> Any`
  - `_model_info(agent) -> Any`
  - `_workdir_roots(agent) -> list[str]`
  - `_skill_roots_for_fingerprint() -> list[str]`
- Notable constants: `_CONTEXT_PROMPT_KEY_MARKERS`, `_CONTEXT_PROMPT_KEYS`.

## Runtime Contracts

- Helper modules own reusable framework APIs and must preserve public callers unless all callers, tests, and docs are updated together.
- `fingerprint` covers only the *inputs* of the build: prompt files under the agent's prompt paths, every `SKILL.md` under the skill roots, each plugin's `plugin.yaml`/`config.json`/`default_config.yaml`, the behavior-rules file, `.promptinclude.md` files under the workdir roots, `usr/settings.json`, `usr/secrets.env`, plus profile, knowledge subdirs, project digest, model config, and `_EPOCH`. Any real change invalidates the cached prompt; unrelated `context.data` churn does not.
- Cache scope is **one agent (one chat)**, deliberately not shared between chats: `system_prompt` extensions inject per-context state (superordinate parent/children/roles, email/Telegram/WhatsApp handlers, project prompt-include, behavior rules) that this fingerprint does not cover.
- `_EPOCH` MUST stay part of the memo key. `bump_epoch()` fires **mid-turn** from `set_settings()` and `clear_plugin_cache()`, and the epoch is part of the payload; keying the per-turn memo on `agent._turn_started` alone returns the pre-change fingerprint, so the caller would not clear its cached prompt and would reuse a stale one until the next turn.
- The per-turn memo is stored on the agent as `_a0_prompt_fingerprint_memo` keyed on `(agent._turn_started, _EPOCH)`. `_turn_started` is stamped once per **outer** turn by `Agent.monologue`; a caller resetting it per model call defeats the memo.
- `agent._turn_started is None` (or absent) skips the memo and computes directly, so an agent constructed without `__init__` still behaves correctly.
- `_skill_roots_for_fingerprint` memoises `skills.get_skill_roots(None)` on `(_EPOCH, id(skills))` because the enumeration globs nine patterns; skill *content* changes are still caught because `_stats()` stats every manifest on every call.

## Cross-Module Contracts

- `agent.py` is the only production caller. `Agent.monologue` resets `_turn_started`, `_prompt_fingerprint_turn`, `_system_prompt_cache`, `_system_prompt_replacements_cache` once per outer turn; `Agent.prepare_prompt` computes the fingerprint, rebuilds `get_system_prompt` only on a change, and caches the result per agent.
- **Side-effect contract in `agent.py`:** `responses_history.start_prompt` pops `responses_prompt_replacements` every iteration and only the `system_prompt` extensions (`_10_main_prompt`, `_11_tools_prompt`, `_12_mcp_prompt`, via `responses_tools.register_prompt`) rebuild it. Because a cache hit skips `get_system_prompt`, `prepare_prompt` snapshots the dict into `agent._system_prompt_replacements_cache` on a miss and restores it on a hit. Without that restore the dict is empty from iteration 2 on: the tool-doc replacement stops applying (full text docs ship beside the native schemas) and the native protocol replacements vanish, silently reverting Responses mode to the text-JSON reply protocol. This changes `params_temporary`, not the prompt text, so text equality cannot detect it — `tests/test_prompt_protocol.py::test_warm_system_prompt_cache_restores_responses_prompt_replacements` pins it.
- Invalidation points that call `bump_epoch()`: `helpers/settings.py` `set_settings`, and `helpers/plugins.py` `clear_plugin_cache`. Adding another prompt-input source requires bumping the epoch from wherever it changes.
- Every call site must tolerate a signature/state change here: the cache is a latency optimisation, so a wrong fingerprint costs a rebuild, never a wrong prompt.

## Key Concepts

- Fingerprinting is stat-based (`st_mtime_ns`, `st_size`) plus a small context/model digest, so it is cheap relative to the build it guards.
- Measured on this tree: the first `get_system_prompt` in a turn costs ~2.4-2.5 s for ~133 KB of prompt, a warm cache hit ~0.003 ms, the first `fingerprint` ~349 ms and the memoised one ~0.009 ms.
- `_CONTEXT_PROMPT_KEY_MARKERS` intentionally excludes `loaded_skills`: skills are injected in `message_loop_prompts_after`, not into the system prompt, so including it made every mid-turn skill load drop the cache.

## Work Guidance

- Preserve public helper APIs used by core code and plugins unless every caller is updated.
- Keep path, auth, secret, persistence, network, and subprocess behavior explicit and bounded.
- Prefer adding cohesive helper functions here only when behavior is reused across modules.
- When adding a prompt input, add it to the payload **and** find the writer that must call `bump_epoch()`.

## Verification

- Run targeted tests for changed helper behavior; run security regressions when changing path or secret inputs.
- `tests/test_prompt_protocol.py::test_warm_system_prompt_cache_restores_responses_prompt_replacements` drives the real `Agent.prepare_prompt` twice and asserts the replacements survive a cache hit and that `get_system_prompt` ran exactly once. Deleting the restore branch fails it with `got {} on iteration 2`.
- `tests/test_default_prompt_budget.py`, `tests/test_responses_tools.py`, `tests/test_prompt_catalogs.py`, and `tests/test_leaked_tool_call_integration.py` verify the cached prompt is byte-identical to a freshly built one (they assert real prompt content, not cache behaviour).
- Verify file-level documentation coverage with a shell loop that checks every `helpers/*.py` has a matching `helpers/*.py.dox.md`.

## Child DOX Index

No child DOX files.

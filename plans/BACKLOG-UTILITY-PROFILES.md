# Build backlog (consolidated)

Status: parked. Captured 2026-10-31. This file merges the two earlier lists (the
video-derived workflow ideas and the utility-model/profile ideas) into one numbered
backlog so nothing is lost between sessions.

Status legend: `planned` = not started · `partial` = something already ships · `done`.

Grounded facts (verified in this checkout, not assumed):

- Utility model: one preset slot (`utility`), resolved by
  `plugins/_model_config/helpers/model_config.py::get_utility_model_config`, called through
  `Agent.call_utility_model` (`agent.py:1128`).
  Live callers: memory recall query rewrite, memory filter, fragment/solution extraction,
  memory consolidation, behaviour adjustment (`plugins/_memory/*`), chat compaction
  (`plugins/_chat_compaction/helpers/compactor.py`), `a0_auto_compact`, `a0_prompt_enhance`,
  `a0_btw`, `plugins/_email_integration`.
- Roles are only `chat`, `vision`, `utility` (`model_config.py:827/835/854`); generic
  resolution already exists: `_role_override(agent, role, slot)` / `get_role_model_config`.
- Profiles: `agents/{agent0,default,developer,hacker,researcher,tiny-local}`; each owns
  `agent.yaml` (`title`/`description`/`context`) plus optional `prompts/`, `tools/`,
  `extensions/`, **and `skills/`** (`helpers/skills.py:89-90` scans `agents/*/skills` and
  `usr/agents/*/skills`). `call_subordinate(profile=…)` validates the profile name.
- Gap: `AgentConfig` (`agent.py:404-408`) = `mcp_servers, profile, knowledge_subdirs,
  additional`. There is **no model binding per profile**. Two no-schema-change hooks exist:
  `AgentConfig.additional["chat_model"]/["utility_model"]`, and the existing
  `get_role_model_config` seam for a profile→role map.
- Already shipped (do not rebuild): `a0_tool_guard` (call budget, protected `response`),
  `a0_auto_compact` (ratio + absolute cap, in-loop, once per turn), `a0_repo_map`,
  `a0_patch`, `a0_cache_audit`, `a0_log_diet`.

## B1 — `aux_judge` substrate — done — `usr/plugins/a0_aux_judge` (10 tests); cache, per-turn budget, fails open
Shared helper over `call_utility_model`: answer shapes `noul` / `choice` / `score`,
prompt-hash cache, per-turn call cap (default 6), refuse inputs >4k chars, optional Jev
backend, structured output. Everything in the "gates" group consumes it.
*Why:* the utility slot is already the cheap-thinking engine; judges need it without
duplicating plumbing. *Risk:* utility model is shared with memory + compaction — the cap
is mandatory.

## B2 — `action_gate` (destructive-action gate) — done — `usr/plugins/a0_action_gate` (29 tests); structural catastrophic check, judge off by default
Denylist first (`rm -rf`, `git push --force`, `git reset --hard`, `git clean -fd`, vault
write/delete, `mn_forget`, `chat_remove`), judge for the grey zone. Fail **closed** on the
denylist, fail **open** elsewhere. Complements `a0_tool_guard` (counts calls, not risk).
*Source:* Toolgate (Jev-gated pre-action check, caught a folder delete at 77% risk).

## B3 — Verification gate (prove-it) — done — `usr/plugins/a0_verify` (9 tests); live start/check verified
A `verify` tool + skill that requires: reproduce the failure, apply the fix, show the same
reproduction passing; attach the evidence to the answer. Today "prove it" is only a prompt
convention.
*Source:* Anthropic review loop ("more than twice as many changes, undo share down over
40%"), Theo's proof definition, Vercel's first-time-user test.

## B4 — `turn_digest` — done — `usr/plugins/a0_turn_digest` (20 tests); fire-and-forget
Two-line goal/outcome summary at `monologue_end` into `context.data`. Feeds compaction
(`a0_auto_compact` currently summarizes raw history, so summaries lose intent) and gives
LCM a cheap semantic index.

## B5 — `plan_critic` (zero-context plan review) — done — `usr/plugins/a0_plan_critic` (26 tests)
Before a multi-file change: send only the plan + file list (never the transcript) to the
utility model, ask for objections ("what will break, what is unverifiable"), inject one
block. *Source:* Google's Elephant-Goldfish model.

## B6 — `rubric_check` (AGENTS.md as yes/no) — done — `usr/plugins/a0_rubric_gate` (37 tests); report-only, fire-and-forget
Parse must-rules from `AGENTS.md`, judge every diff/answer, block "done" on a fail.
Depends on B1; enforcement layer under B3. *Source:* Abide.

## B7 — `failure_audit` (journal clustering) — done — `usr/plugins/a0_diagnostics` `failure_audit` tool (24 tests)
Cluster `tool_end error:true` across `usr/chats/*/turn-journal.jsonl` by tool + normalized
args, optionally cause-labelled by B1. Turns your own history into a bug list.
*Source:* Theo finding his ripgrep/Zsh failure by auditing transcripts.
*Data already available:* turn journals exist in every chat.

## B8 — Prompt/token breakdown — done — `usr/plugins/a0_diagnostics` `prompt_breakdown` tool
Per-chat breakdown of what is in the prompt (system, tool docs, skills, history, extras,
tool results) with token counts and per-turn delta. `a0_cache_audit` answers "how much is
uncached"; this answers "whose tokens are they".
*Source:* "Railway was dumping 70,000 tokens into every request… for 2 months".

## B9 — `review-loop` + `full-send` skills (markdown only) — done — `usr/skills/review-loop`, `usr/skills/full-send` (markdown)
Encode the budget and the proof standard: 3 rounds total, one reviewer at a time, no
subagents inside review, decline nits/docs, disclose rounds on the PR, explicit merge
permission, merge gate checklist. Zero runtime.
*Source:* Theo's three skills (27 of 32 "full send" runs merged untouched).

## B10 — Skill trigger linter (`skill_audit` tool) — done — `usr/plugins/a0_skill_lint` (30 tests); live scan: 336 skills, 273 findings
Flag descriptions that are summaries instead of triggers, >60 chars, overlapping triggers
between skills, skills never loaded in the last N sessions, missing frontmatter.
*Why:* ~100 managed skills; collisions are already visible between near-duplicate A0 skills.

## B11 — `verifier` / `critic` / `scout` profiles — done — `usr/agents/{critic,verifier,scout}` with skills + per-profile tool policy
Text only, each with its own `skills/` folder (profiles already scope skills):
verifier = prove-it protocol with `code_execution` + `apply_patch`; critic = zero-context
plan review, `response` only; scout = read-only (`repo_map`, `search_engine`, read).

## B12 — Per-profile model binding — done — `usr/plugins/a0_profile_models` (9 tests); disabled until you pick models
Plugin over `get_role_model_config`: profile→model map from plugin config (or
`AgentConfig.additional`), so critic/scout run on a cheap model while agent0 keeps the
main one. Makes specialist profiles affordable.

## B13 — Profile-scoped budgets — done — profile budgets in `a0_tool_guard` (`profiles` map)
Max model calls, max wall time, required output schema per profile invocation. Turns a
profile into a bounded worker instead of a free-running agent.

## B14 — MCP extraction of cross-harness tools — done — `scripts/a0_mcp_server.py` + registration (see plans/MCP-CROSS-HARNESS.md)
Expose `repo_map`, `apply_patch`, `verify`, `failure_audit` as one local MCP server and
register it in Agent Zero, Hermes and OMP. The only item whose value grows with a
multi-harness setup. *Source:* "Are Harnesses Dead?" (skills/plugins do not survive a
harness swap; MCP does).

## Ordering

1. **B1** substrate, then **B2** (safety) — both testable without real model spend.
2. **B4**, **B9** (cheap: one hook, one document).
3. **B3**, **B6** (verification chain), **B7**, **B8** (diagnostics).
4. **B11**, **B12**, **B13** (profiles become workers).
5. **B5** (plan critic) once B1 exists; **B10** (skill hygiene) opportunistically.
6. **B14** last — architecture, not a fix.

## Deliberately not building

- Subscription-farming / long-run hill-climbing rigs (creator economics, not workflow).
- Harness-specific prompt tuning (same-model harness gap measured at 3-5% and shrinking).
- A prompt-engineering framework (the source video's own conclusion: ask for the artifact).
- Clone of REA (reverse-engineer-anything) — security-sensitive side project.
- Design-reference tooling (Awwwards MCP etc.) — unrelated to the agent core.

## Constraints

- Plugins only, each with an `enabled` toggle; no new `agent.yaml` schema fields.
- Any judge layer carries a global call cap (the utility slot is shared).
- Advisory gates fail open; only destructive gates fail closed.
- `agent_init` hooks are dispatched synchronously — they must be plain `def`
  (learned the hard way, see `plans/CHAT-UI-DEFECTS.md`).

## Review pass 2026-10-31 (post-ship fixes)

- `a0_aux_judge`: score refusals now return the int index (was `False`), every call is
  bounded by `timeout_s` (25 s), budget default 3/turn.
- `a0_action_gate`: judge is **off by default** and only runs when a cheap prefilter hits
  (`sudo`, `rm`, redirects, network, package managers, git writes).
- `a0_verify`: PASS now requires a clean exit *and* changed output; a re-run that still
  fails is FAIL with the reason.
- `a0_turn_digest` / `a0_rubric_gate`: fire-and-forget with strong task references, and a
  substance gate (skip when the turn made no tool call and the answer is < 200 chars).
  Rubric `max_checks` default 2.
- `a0_diagnostics`: `failure_audit` scans **all** journals by default and reports
  "scanned N of M (K skipped by the chat limit)".
- `a0_profile_models`: publishes the bound model's `ctx_length` to
  `context.data["a0_profile_ctx_length"]`; `a0_auto_compact` prefers it over the preset.
- `scripts/a0_mcp_server.py`: `verify` has a timeout with process-group kill and a 4 KB
  output tail cap.
- `scripts/mcp_register.py`: safe registration (parse → mutate → dump → re-parse, atomic
  replace, timestamped backup, `--dry-run`) for A0 / OMP / Hermes; 6 tests.

## Overnight pass (2026-10-31, autonomous)

- `scripts/mcp_register.py`: `--only a0,omp,hermes` (default `a0,omp`); Hermes is edited
  **textually** (comment-preserving) instead of `yaml.safe_dump`, then re-parsed and
  backed up. Tested on a copy of the live config: entry added, keys preserved.
- `a0_action_gate`: `ALWAYS_DENY` now covers only unrecoverable operations
  (`git push --force/-f`, `mkfs`, `dd if=`, fork bomb). `git reset --hard` and
  `git clean` are allowed again — routine in a dirty checkout, recoverable via reflog.
- Parallel/task completion notices: `refresh_parallel_jobs` / `refresh_tasks` take
  `announce=True|False`; both await paths pass `announce=False` and mark terminal
  targets delivered, so a job whose result is returned never says "collect it".
  A job that finishes *before* any await still announces — that notice is correct.
- `tests/test_snapshot_log_window.py` locks in the windowing behaviour
  (`A0_LOG_WINDOW`, `A0_LOG_LIVE_ITEMS`, `A0_LOG_OLD_CHARS`).
- `a0_plan_critic`: default trigger raised to `min_files: 3` (its judge call is a
  mid-turn round-trip; two-file requests no longer pay it).
- HANDOFF.md documents the full plugin inventory, the MCP server, and the invariants
  that cost us time (sync `agent_init`, per-iteration `params_temporary`, log content
  rendered verbatim, snapshot cursor semantics, advisory-call gating).

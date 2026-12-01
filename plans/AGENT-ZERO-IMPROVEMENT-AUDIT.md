# Agent Zero Improvement Audit

> Read-only audit. No source files were modified. Planned at commit
> `668525c6` (2026-10-25). Evidence paths are from `/home/walos/G/work/agent-zero-native`.

## Skills used
`improve`, `deepen-architecture`, `survey-context`, `assess-impact`,
`design-interface`, `omp-install-inventory`, `find-omp-session-history`,
`agent-reach`, `evidence-backed-web-research-brief`, `define-success`.

## Method
- Mapped A0 core (`agent.py`, `models.py`, `helpers/`, `webui/`, 43 bundled plugins, 20 extension points).
- Inventoried Hermes (`~/.hermes/config.yaml`, 43 user plugins, 30 enabled) and OMP (`~/.omp/agent/config.yml`, 84 managed skills, extensions).
- Sampled prior OMP session corpus (managed A0 skills + matching transcripts) and Hermes state/logs; FTS tokenization returned unrelated hits, so session claims rely on managed-skill summaries and measured turns. Findings are calibrated verified vs suspected.
- Compared architecture against LangGraph, OpenAI Agents SDK, Claude Agent SDK, Google ADK, Letta, OpenHands, PydanticAI, CrewAI/AutoGen.
- Measured A0 vs Hermes on the same models and the same tool task.

## Current measured baseline
- A0 lazy startup: **0.01 s** index vs **4.2–4.7 s** eager; probe PASS at 90 chats (0 MiB delta).
- A0 tool task medians: **7.58 s** DeepSeek (low reasoning + speed rules), **5.60 s** Gemini.
- Hermes same task medians: **7.98 s** DeepSeek, **8.04 s** Gemini.
- Hermes internal: API 1 **3.61 s**, tool **0.34 s**, tool→next API **0.037 s**.
- A0 post-tool prompt rebuild: **0.17–0.29 s**; system stage cached at 0.011 s.
- A0 live prompt: **52,766 chars / 13.2k tokens**; Hermes first-call prompt ~30.7k tokens.
- Full tests: 2,274 passed, 4 skipped, 1 flaky (`test_defer_lifecycle`, passes standalone). Root `pytest` also collects user `usr/` tests; use `pytest tests`.

## Findings

| # | Finding | Cat | Impact | Effort | Risk | Confidence | Basis | Plugin impact |
|---|---|---|---|---|---|---|---|---|
| 1 | Unbounded agent tool loop; no max-turns/cost budget | perf/reliability | extra tool rounds and runaway tasks | S | LOW | HIGH | verified (`agent.py:406-560`) | Additive config/hook |
| 2 | Sequential prompt extensions with no per-hook timeout; workdir render 0.15 s | perf | 0.15–0.19 s post-tool overhead; a bad hook can wedge a turn | M | MED | HIGH | verified timing; existing `file_tree` cache needs hit-rate audit | Preserve hook names |
| 3 | Whole-chat JSON serialized/overwritten on every save | perf/reliability | O(history) save; largest chat.json 5.47 MB, corpus 2.3 GB / 90 chats | L | MED | HIGH | verified (`persist_chat.py:52-62,452`; measured 0.03 s serialize + 0.12 s dumps + 0.01 s write for 5.5 MB) | Keep `chat.json` format |
| 4 | UI startup loads ~3 MB bundle/134 scripts; plugin pollers run continuously | perf | first row ~2–3 s; idle CPU/network | M | MED | HIGH | verified (browser resource timing) | Keep asset routes |
| 5 | No mid-turn durable checkpoint/resume | reliability | crash loses tool progress; no replay | L | MED | HIGH | verified (no journal path) | Additive journal |
| 6 | Model presets only; no roles, fallback chain, or MoA | feature/perf | one provider failure stalls; no cheap/strong routing | M | MED | HIGH | verified preset schema | Extend presets |
| 7 | No built-in turn/API/tool metrics or traces | observability | Hermes required an external plugin; A0 needs env hacks | S | LOW | HIGH | verified | Additive events |
| 8 | Native multiple `function_calls` in one response execute sequentially | perf | independent calls serialize; A0 already has an explicit `parallel` tool | L | HIGH | MED | verified (`agent.py:1156-1173`; `tools/parallel.py`, `helpers/parallel_tools.py`) | Hook ordering gate |
| 9 | No sandbox/tool runtime seam; host shell only | security | no isolation for untrusted tools | L | HIGH | MED | verified default host execution | Preserve tool names |
| 10 | Memory is a plugin feature, not a provider contract (no blocks/archival) | feature | no always-visible core memory/shared blocks | M | MED | MED | suspected: plugin surface exists but no provider contract | New provider seam |
| 11 | Tool policy can allow/block but has no interactive approval gate | security | sensitive tools cannot pause for consent | M | LOW | HIGH | verified (`helpers/tool_policy.py`; no approval hook) | Add approval hook |
| 12 | Chat index is a JSON sidecar with in-process cache | reliability/perf | concurrent writers/restart races; no query/index | M | MED | MED | suspected until concurrency test | Internal format |
| 13 | Root test collection picks up `usr/` user tests; one flaky suite test | DX/tests | false failures, slow feedback | S | LOW | HIGH | verified | None |
| 14 | No eval/perf budget in CI | DX | regressions land silently | M | LOW | HIGH | verified | Additive tests |
| 15 | UI state pushes still serialize full context/log metadata | perf | large snapshots on busy chats | M | MED | MED | suspected until payload profile | Keep protocol |

**Accepted by design:** live `:5000` has authentication disabled at the user's explicit request; not a finding or recommendation.

## Cross-framework comparison

| Capability | A0 today | Hermes | OMP | Best external reference |
|---|---|---|---|---|
| Turn/tool budget | absent | `max_turns` | task limits | Claude `max_turns`/budget [1] |
| Durable step state | whole-chat JSON | sessions DB | checkpoint/rewind | LangGraph checkpoints [2], PydanticAI [3] |
| HITL / approvals | tool policy only | approvals config | advisor/plan gates | LangGraph interrupts [2], OpenAI guardrails [4] |
| Model roles/fallback | presets | fallback + MoA + aux slots | 10 model roles + fallback | OMP roles, Hermes MoA |
| Memory | plugin | mnemosyne | hindsight | Letta blocks/archival [5] |
| Subagents | superordinates/parallel plugins | delegate/MoA | high-concurrency tasks | Claude subagents [1] |
| Sandbox | host shell | terminal/container | host/background | OpenHands sandbox [6], OpenAI sandbox agents [4] |
| Observability | none built-in | plugin | session usage DB | OpenAI tracing [4], Pydantic Logfire [3] |
| UI asset loading | full bundle | dashboard | TUI/web | Claude tool search/lazy tools [1] |

Sources:
1. https://code.claude.com/docs/en/agent-sdk/agent-loop
2. https://docs.langchain.com/oss/python/langgraph/checkpointers
3. https://pydantic.dev/docs/ai/capabilities/durable_execution/overview
4. https://openai.github.io/openai-agents-python/
5. https://docs.letta.com/v1-sdk/memory/memory-blocks/index.md
6. https://docs.openhands.dev/openhands/usage/sandboxes/overview
7. https://adk.dev/get-started/about/
8. https://www.langchain.com/resources/ai-agent-frameworks

## Features worth porting
### From Hermes
- Model roles + fallback chains + MoA; auxiliary model slots (vision, compression, title, memory query, triage, curator, web extract).
- Context compression and explicit compaction policy.
- Approval gates and capability-scoped tools.
- Session DB with per-session token/tool usage.
- Gateway platforms (A2A/api server), session search/mesh, workflows/kanban.
- Mnemosyne memory provider, skills hub, toolaria, web-chain.

### From OMP
- 10 model roles with fallback chains and per-agent overrides.
- Advisor review pass; hindsight memory; checkpoint/rewind; branch summaries.
- LSP tools; parallel subagent concurrency; auto-background bash.
- Commit map-reduce; autolearn/skill synthesis; configurable compaction method order.
- Durable learn/managed-skill library.

## Plugin compatibility contract for every change
- Keep **extension point names and signatures**; add new points, never repurpose old ones.
- Keep `plugin.yaml`, tool names/JSON contracts, prompt paths, plugin asset routes, API routes.
- Keep `usr/` layout and `chat.json` readable; new indexes/journals are additive.
- New behavior defaults preserve existing behavior; feature flags opt-in.
- Add contract tests with a fixture plugin for every changed hook.
- `AGENTS.md`/DOX rules: `agent.py`/`initialize.py` changes require explicit approval and tests.

## Plugin compatibility matrix

| Proposal | Extension points/hooks | Tool schema / `LoopData` | On-disk formats | Classification |
|---|---|---|---|---|
| 001 turn budget/metrics | adds `turn_metrics` event; no change to existing hooks | tool JSON untouched | adds `usr/metrics/turns.jsonl` | additive |
| 002 hook timeout | `helpers/extension.py` behavior only; names/signatures unchanged | untouched | none | additive (default timeout 10 s, configurable) |
| 003 turn journal | none | history/tool result objects unchanged | adds `usr/chats/<id>/turn-journal.jsonl`; `chat.json` unchanged | additive |
| 004 tool runtime | `tool_execute_before/after` ordering may change under parallel reads | tool names/args/results unchanged | none | additive adapter, but **parallel hook ordering is a compatibility gate** |
| 005 model roles/fallback | none | `LoopData` untouched | optional preset fields only | additive; legacy presets unchanged |
| deferred SQLite/chat store | none | none | `chat.json` must remain exportable | internal migration, breaking only if export dropped |

## Recommended execution order
1. `001-turn-budget-and-metrics.md` (S, unblocks measurement and stops runaway loops)
2. `002-prompt-hook-timeouts.md` (M, prevents plugin wedges; low risk)
3. `003-durable-turn-journal.md` (L, reliability; after metrics)
4. `004-tool-runtime-parallel.md` (L, security/perf; after journal)
5. `005-model-roles-fallback.md` (M, feature/availability)

Deferred but valuable: memory provider/blocks, UI lazy plugin assets, chat persistence SQLite/index, approval gate, evaluation harness.

## Findings considered and rejected
- "Remove all tools from the prompt": breaks plugin/tool discoverability; use tool-policy/lazy schemas instead.
- "Replace the extension system": would break every plugin; deepen it behind the same interface.
- "Cache workdir scans with a TTL": correctness risk—agent-created files must appear next call; use structural signature/invalidation instead.
- "Make lazy chat hydration default immediately": branch/running-task paths still need coverage; keep env-gated.
- "Disable plugin pollers globally": features depend on them; throttle when hidden/lazy-load components instead.

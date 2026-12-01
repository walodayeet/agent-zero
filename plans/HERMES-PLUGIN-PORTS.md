# Hermes plugin port matrix

Source: `/home/walos/.hermes/plugins` (43 dirs) and actual enabled entries in
`~/.hermes/config.yaml`. This is an audit trail; **not all 43 are ported**.

Status: `ported` = A0 plugin/tool exists and was smoke/tested; `existing` = prior
A0 port; `superseded` = A0 core already covers it; `host-bound` = depends on
Hermes dashboard/session/terminal APIs; `deferred` = portable but not built.

| Hermes plugin | Status | A0 target / blocker |
|---|---|---|
| time-anchor | ported | `usr/plugins/a0_time_anchor` |
| time-gap | ported | `usr/plugins/a0_time_gap` |
| evey-verification | ported | `usr/plugins/a0_evey_verification` |
| hermes-vault-secrets | existing | `a0_vault` read-only subset |
| hermes-lcm | existing | `a0_lcm` |
| mnemosyne | existing | `a0_mnemosyne` |
| web-chain | existing | `a0_webchain` |
| web-deepseek | existing | `a0_websearch` |
| kanban-gantt | existing (partial) | `a0_kanban`; Gantt extras missing |
| btw | existing | `a0_btw` |
| btw-backend | existing | `a0_btw` |
| turn-bench | superseded | native `helpers/turn_metrics.py` |
| caveman | ported | `usr/plugins/a0_caveman`; prompt hook + level tool |
| skill-retrieval | deferred | needs A0 skills BM25 hook |
| toolaria | ported | `usr/plugins/a0_tool_output_limiter`; allowlisted search/probe outputs, 0600 blobs, fetch tool |
| mnemosyne-distill | deferred | session-end hook + Mnemosyne API |
| session-search | host-bound | Hermes `state.db` + dashboard search UI |
| session-mesh | host-bound | Hermes session IDs + mesh UI |
| mesh-ui | host-bound | Hermes Desktop dashboard |
| project-orchestrator | deferred | A0 `_orchestrator` exists, mapping unverified |
| orchestrator-ui | host-bound | Hermes project dashboard |
| hermes-memory-ui | host-bound | multi-backend dashboard |
| hermes-workflows | host-bound | Node/TS workflow engine + Kanban/dashboard |
| file-ops | deferred | file manager API + WebUI |
| drafts | deferred | Markdown store + composer UI |
| tasks | deferred | tasks.md semantics; A0 kanban differs |
| homeassistant | deferred | HA gateway/tools; no A0 adapter |
| zalo | host-bound | Node zca-js gateway adapter |
| platforms | host-bound | Hermes gateway platform protocol |
| herdr-agent-state | host-bound | Herdr lifecycle API (rejected by user) |
| hermes-herdr-bg | removed | generated port deleted; user rejected Herdr |
| hermes-herald | deferred | Hermes remote run/ledger APIs |
| hermes-jev | deferred | Nerve 16 tools + Hermes Kanban/SSH/Laya/OpenJev contracts; no A0 port yet |
| hermes-jev-toolkit | ported | `usr/plugins/a0_jev_toolkit`; 25 offline tests; live `jev_review_triage` ok:true with key |
| jev-memory-router | ported | `usr/plugins/a0_jev_memory_router`; enabled; 28 offline tests |
| jev-tool-router | ported | `usr/plugins/a0_jev_tool_router`; enabled/shadow; 56 offline tests |
| typesafe-skill-router | ported | `usr/plugins/a0_typesafe_skill_router`; enabled; 55 offline tests; live local route works |
| tailgate | deferred | job source adapters/notification |
| delegate-task-advanced | deferred | A0 subagent/profile API mapping |
| insight-backend | deferred | stateless completion/SSE backend |
| bot-horizon | host-bound | Hermes profile/state dashboard |
| curator-evolver | deferred | large Hermes evidence/evolution engine; not ported |
| hermes-curator-evolver | deferred | same; not ported |

## Ported-now details

- `a0_time_anchor`: per-turn `[now: ...]` prompt extra. Compile + fake-hook test.
- `a0_time_gap`: first prompt-build only; emits only after gap/date rollover; tested two-iteration behavior.
- `a0_evey_verification`: four stateless tools, 14 tests, marked `concurrency_safe=True`.
- `a0_browser_vault`: Bitwarden Password Manager `status/list/fill`; server-side secret, exact-origin check, no password output. Requires `BW_SESSION`; currently locked. No unlock/save_login/TOTP.
- `a0_bitwarden_secrets`: separate BWS API-key source; **disabled** (`.toggle-0`).

## Host-bound seam rule

Do not fake Hermes dashboard/session/terminal contracts. Port backend logic only
when A0 has a native tool/hook/UI seam. Keep new UI plugins lazy
(`A0_LAZY_WEBUI=1`) and opt-in by default.

## Mnemosyne / Vault addendum

- Hermes Mnemosyne DB (4,273 working / 659 episodic) copied into A0 via SQLite backup; integrity_check ok.
- Full provider surface exposed as `a0_mnemosyne_provider` (`mnemosyne_tools` + `mnemosyne_call`, 47 tools).
- `a0_vault` now has read/list/status/write/delete and startup env sync from `ai/hermes-agent-keys`; runtime-protected env names are blocked.

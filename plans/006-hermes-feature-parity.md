# Hermes feature parity notes

Source: `/home/walos/.hermes/config.yaml`, `/home/walos/.hermes/plugins` (43 dirs),
`/home/walos/.hermes/hermes-agent`. This is a working port map, not a promise of
behavioral parity.

## Active Hermes features inspected

| Feature | Hermes | A0 status |
|---|---|---|
| Password vault | `vault.bitwarden` + `bw` CLI; `browser_vault` fills page logins | **Ported core**: `a0_browser_vault` status/list/fill; server-side secret, exact-origin guard, no secret in tool output. Currently `bw` reports **locked**; unlock outside A0. |
| Secrets Manager | `secrets.bitwarden` (BWS) disabled in Hermes | Optional `a0_bitwarden_secrets`; disabled until `BWS_ACCESS_TOKEN` exists. Separate from Password Manager. |
| HashiCorp Vault | enabled, KV v2, `vault.terahonyx.online`, mount `ai` | `a0_vault` configured to same `.online` address/token (0600); `vault_status` + secret read tested |
| Browser | local CDP, `browser_vault` | `_browser` + new `a0_browser_vault` |
| Memory | Mnemosyne provider | `a0_mnemosyne` + full provider proxy `a0_mnemosyne_provider`; Hermes DB copied |
| Context engine | LCM | `a0_lcm` |
| Compression | enabled, ratio/threshold | `_chat_compaction`; not full policy parity |
| MoA | enabled presets/reference models | **Missing** |
| Fallback providers | `omni` fallback list | Chat fallback implemented; utility/vision not |
| Auxiliary roles | vision/compression/memory query/title | Role getters wired; UI/most callers pending |
| Tool loop guardrails | warnings + optional hard stop | Turn budget/limits; no warning classifier |
| Toolaria | oversized results → blobs/excerpts | **Ported**: `a0_tool_output_limiter`; only search/probe outputs, 0600 blobs, fetch tool |
| Time anchor/gap | prompt hooks | **Ported**: `a0_time_anchor`, `a0_time_gap` |
| Verification | URL/repo/endpoint/DNS preflight | **Ported**: `a0_evey_verification` (4 tools) |
| Skill routing | BM25/TypeSafe | `a0_typesafe_skill_router` enabled; live local route resolved `fleet-operator` |
| Session search/mesh | DB/UI | **Missing**; `_memory` is not session search |
| Workflows/Kanban | visual workflows, kanban | `a0_kanban` partial; workflow engine missing |
| STT/TTS/voice | whisper/kokoro | `_whisper_stt`, `_kokoro_tts` |
| Gateway | a2a/api_server/webhook | `_a0_acp`, `_a0_connector`, `a2a_async`; webhook not verified |
| Approvals | mode off | Not ported (out of scope) |
| Herdr background | Herdr pane jobs | Removed; user rejected Herdr |
| Turn bench | JSONL API/tool timing | Native `turn_metrics` supersedes |
| Web search/chain | DeepSeek/web-chain | `a0_websearch`, `a0_webchain` |

## Port decisions

- Keep host-specific/dashboard/desktop/gateway plugins out unless there is an A0 native surface.
- Password Manager (`bw`) is the active vault path; BWS is a separate API-key source.
- Do not expose passwords, unlock prompts, or secret values in model-visible output.
- Browser vault fill requires exact origin match and a server-side `bw` read.
- UI plugin additions must stay lazy: `A0_LAZY_WEBUI=1` and client fetch-on-demand.

## Verification

- `scripts/plugin_smoke.py`: manifest + Python compile across bundled and installed plugins.
- `a0_browser_vault/tests`: origin parsing/filter and fill-origin script guard.
- `a0_evey_verification/tests`: 14 tests passed.
- Live Bitwarden status probe: `bw` installed, vault locked.

## New ports verification

- `a0_jev_toolkit`: 4 tools; 25 offline tests; live `jev_review_triage` returned `ok:true`.
- `a0_jev_memory_router`: enabled hook; 28 offline tests; A0 Mnemosyne DB has test memory, early DB was empty.
- `a0_jev_tool_router`: enabled/shadow; 56 offline tests; live status 66 catalog entries.
- `a0_typesafe_skill_router`: 55 offline tests; live local route resolved `fleet-operator`.
- `a0_tool_output_limiter`: allowlisted search/probe results only; 2 tests.
- `hermes-jev` (Nerve): **not ported**; 16 tools plus Kanban/SSH/Laya/OpenJev host contracts.

# Plan 005: Model roles, fallback chains, and auxiliary slots

> Executor: follow steps; run every verification; honor STOP conditions.
> Drift check: `git diff --stat 668525c6..HEAD -- plugins/_model_config helpers/settings.py tests/`

## Status
- Priority: P2
- Effort: M
- Risk: MED
- Depends on: none
- Category: feature / availability
- Planned at: commit `668525c6`, 2026-10-25

## Implementation
- `plugins/_model_config/helpers/model_config.py`: optional preset `roles` and `fallback`; `_clean_preset_for_file` + UI preserve both; `_role_override()` wires chat/utility/vision getters; `get_chat_fallback_configs()` + `build_chat_model_from_config()`.
- `agent.py`: bounded **chat** fallback on auth/credit/rate/5xx/connection errors before any streamed chunk; `model_fallback` journal event; no replay after partial output. Utility calls are not wrapped yet.
- Legacy presets and provider IDs unchanged. Verified on 5002: primary refused, fallback answered `FALLBACK_OK`, journal recorded `model_fallback`.
- Utility and vision getters now consume configured roles directly; legacy presets without `roles` are unchanged. UI/API round-trip covered.

## Why this matters
A0 has chat/utility/embedding per preset, but no fallback chain, role-specific
models, or auxiliary model slots. Hermes has fallback providers, MoA, and 17
auxiliary roles; OMP has 10 model roles and fallback chains. A provider failure
currently stalls the whole chat.

## Current state
- Presets live in `usr/plugins/_model_config/presets.yaml`; schema in
  `plugins/_model_config/helpers/model_config.py` (`chat`, `utility`,
  `embedding`, `kwargs`).
- Model calls resolve presets per agent/chat; no fallback loop in `models.py`.
- `~/.hermes/config.yaml` and `~/.omp/agent/config.yml` provide role names:
  vision, compression, title, memory-query, triage, curator, monitor, etc.

## Scope
In scope: `plugins/_model_config/helpers/model_config.py`, schema/defaults,
`models.py` fallback wrapper, model config API/UI minimal, tests.
Out of scope: changing provider IDs, existing preset fields, plugin APIs.

## Steps
### Step 1: Extend preset schema additively
Add optional:
```yaml
roles:
  chat: default
  vision: ...
  title: ...
fallback:
  - {provider: other, name: ..., api_base: ...}
```
Keep `chat`/`utility`/`embedding` unchanged. Unknown keys ignored by old code.

**Verify**: existing preset files load; `pytest tests/test_model_config*` passes.

### Step 2: Resolve roles
`get_*_model_config(agent, role="chat")` returns the role model, falling back to
`chat`. Utility/title/vision callers use explicit roles; no prompt behavior
change until a role is configured.

**Verify**: unit test role fallback and explicit role selection.

### Step 3: Fallback wrapper
Wrap chat/utility calls: try primary, on auth/rate/5xx/timeout switch to the next
fallback entry, with a bounded retry and an event log. Do not retry tool side
effects. Preserve streaming semantics.

**Verify**: fake transport raises 401 then succeeds on fallback; one fallback
event; no duplicate tool call.

### Step 4: API/UI
Expose roles/fallback in model config API; keep old clients working (fields
optional). No new route required.

**Verify**: `/api/plugins/_model_config/model_presets` still returns presets with
extra fields; existing tests pass.

## Done criteria
- [x] Existing model-config tests pass.
- [x] Fallback smoke on 5002: primary failed, fallback returned `FALLBACK_OK`, one `model_fallback` event.
- [x] Legacy presets without roles/fallback behave identically.
- [x] No provider ID or preset name changed.

## STOP conditions
- Streaming cannot be resumed on fallback without replaying tool side effects.
- A fallback would use a different provider key without explicit config.

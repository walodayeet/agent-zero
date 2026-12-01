# Prompt-path latency

Where the seconds between "send" and the first token actually go, and what Agent
Zero does to keep that small.

## Phases

| phase | label in UI | what runs |
|---|---|---|
| ingest | `Waiting for input` | `POST /api/message` → user log item → task scheduled → `turn_start` |
| turn setup | `Building prompt` (until prepare starts) | `monologue_start` extensions (auto-compact gate, memory warm, action gate) |
| prompt build | `Building prompt` | extension classes, system prompt, history, extras, native tool schemas |
| model call | `Calling model` | provider request until the first chunk (`first_chunk_s` in the journal) |
| tools | tool name | tool execution |

## Measured facts

In-process, one process, before any user turn (2026-11-05):

```
cold process     prepare_prompt 4.29 s   tool schemas 0.59 s
after prewarm    prepare_prompt 0.36 s   tool schemas 0.03 s
```

The 4.3 s cold cost is dominated by importing every plugin module that contributes
to the system prompt/history hooks and by rebuilding the native tool schema list.
It repeats for every chat when the process has not warmed those modules.

## What the code does

- **`helpers/plugin_prewarm.py`** — a daemon thread at startup
  (`extensions/python/startup_migration/_32_plugin_prewarm.py`) runs
  `_get_extension_classes` for the hot points and loads the skill index *without
  executing any hook*. This moves the one-time import cost from the user's first
  turn to boot. Disable with `A0_PREWARM_EXTENSIONS=0`; skipped under pytest.
- **Native tool schemas** — `helpers/responses_tools.py` caches the built schema
  list per signature (prompt file stats, policy, MCP names, model provider/model
  and vision flag) process-wide, so a new chat reuses the schema build instead of
  paying ~0.6 s for it. Cleared on plugin changes.
- **System prompt** — cached per agent across turns and invalidated by
  `helpers/prompt_cache.fingerprint()`: prompt-file mtimes, skill manifests, plugin
  manifests/configs, `behavior.md`, project/workdir `*.promptinclude.md`,
  `usr/settings.json`, `usr/secrets.env`, effective model/vision, and the
  prompt-relevant context keys (`project`, `chat_model_override`, `loaded_skills`,
  channel handler keys). Runtime bookkeeping keys (`a0_time_gap_last`,
  `message_queue_seq`, …) are ignored so the cache actually hits between turns.
  It is *not* shared cross-chat: several hooks are context-dependent, so a global
  cache would leak one chat's prompt into another.
  Measured: cold first turn `system+history 0.62 s`, warm turns `0.19–0.22 s`.
- **History** — `history.output()` measured 0.17 s cold / 0.013 s warm on a
  100k-token chat; not a bottleneck.
- **Progress labels** — `Calling model` is set immediately before the provider
  request, so a slow model call can no longer masquerade as "Building prompt".

## Diagnosing a slow turn

`A0_PROMPT_TIMING=1` writes `/tmp/a0-prompt-timing.log`. Marks per turn:

```
api_message_received
loop turn_start
loop monologue_start_begin
loop monologue_start_done
loop iter_start it=0
  prompts_before done / system+history done / prompts_after done /
  render done / tokens done
loop prompt_ready it=0
loop llm_call it=0
loop llm_returned it=0
```

`A0_PROMPT_TIMING=1` also writes per-extension timings to
`/tmp/a0-ext-timing.log` (`message_loop_prompts_*` only). Metrics:
`usr/metrics/turns.jsonl` has `first_chunk_s` and cache fields per model call;
`usr/chats/<id>/turn-journal.jsonl` has `turn_start`/`model_start`/`tool_*` with
durations.

Read it as:

- `api_message_received → turn_start` — queue/scheduling.
- `turn_start → monologue_start_done` — setup hooks (auto-compact gate, memory).
- `monologue_start_done → prompt_ready` — prompt build; expect < 0.5 s after
  prewarm, 1–5 s on the first turn of a fresh process.
- `llm_call → llm_returned` — provider; compare with `first_chunk_s`. A large
  `prompt_tokens` with `cache_hit_ratio: 0` means the prefix cache missed.

## Hidden pre-send work

A `send_message_before` WebUI extension can intercept the send and run its own
model call before the message ever reaches `/api/message` — the UI then shows
"waiting for input" while the request is still client-side. `a0_prompt_enhance`
did exactly that on every send because its store defaulted `enabled: true` and
`beforeSend` checked the flag before the settings fetch resolved. Guardrails now:

- the store defaults to disabled and `beforeSend` awaits the settings promise;
- `/api/plugins/a0_prompt_enhance/enhance` returns 409 for `auto: true` when the
  plugin is disabled.

When a turn feels slow, first confirm the message actually reached the backend
(`usr/chats/<id>/turn-journal.jsonl` gets `turn_start`). No journal means the
delay is client-side.

## What still costs real time

- Provider TTFT on 50–150k-token prompts (3–18 s observed) — network/model, not
  local prompt assembly.
- Long tool calls (terminal/builds) — visible as their own step.
- First turn after a restart before the prewarm thread finishes its imports.

## Related

[Plugin system](plugin-system.md) · [Plugin capabilities](plugin-capabilities.md)

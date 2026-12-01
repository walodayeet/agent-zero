# Extensions

## Source Anchors

- Extension base and discovery: `/a0/helpers/extension.py`
- Backend extension DOX: `/a0/extensions/AGENTS.md`, `/a0/extensions/python/AGENTS.md`
- WebUI extension DOX: `/a0/extensions/webui/AGENTS.md`
- Plugin extension contract: `/a0/plugins/AGENTS.md`
- Example profile note: `/a0/agents/_example/AGENTS.md`

## Python Extension Contract

Backend extensions derive from `helpers.extension.Extension`:

```python
from helpers.extension import Extension

class MyExtension(Extension):
    async def execute(self, **kwargs):
        ...
```

`self.agent` may be `None` for startup or non-agent hooks. Match the arguments supplied by the hook point. Keep imports light because many extensions run in hot paths.

## Python Discovery Layout

`helpers.extension._get_extension_classes(...)` discovers backend extension classes through:

```text
extensions/python/<extension_point>/
```

using `helpers.subagents.get_paths(agent, "extensions/python", extension_point)`.

Common locations:

| Location | Use |
|---|---|
| `extensions/python/<point>/` | Built-in framework extension. |
| `plugins/<plugin>/extensions/python/<point>/` | Bundled plugin extension. |
| `usr/plugins/<plugin>/extensions/python/<point>/` | User plugin extension. |
| `usr/extensions/python/<point>/` | Standalone user extension. Prefer plugin packaging for durable features. |
| Project/profile roots resolved by `helpers.subagents.get_paths(...)` | Scope-specific extension overrides when discovery supports the path. Verify before copying examples. |

The checked-in `_example` profile contains an older-looking `agents/_example/extensions/agent_init/...` sample. Current discovery code expects `extensions/python/<point>`. Treat source code and DOX as authority before copying profile extension layout.

## Ordering And Overrides

- Files are sorted by filename. Numeric prefixes like `_10_`, `_20_`, `_50_` control order.
- Use gaps between prefixes so future extensions can fit between them.
- Discovery de-duplicates by module filename, preserving the first occurrence by search priority.
- Do not bypass secret masking, auth, persistence, or cleanup extensions for convenience.

## Implicit `@extensible` Hooks

Functions decorated with `@extensible` emit two implicit hook points:

```text
_functions/<module>/<qualname>/start
_functions/<module>/<qualname>/end
```

The path preserves every module segment and nested qualname segment. Example:

```text
helpers.something.Outer.Inner.__init__
```

becomes:

```text
_functions/helpers/something/Outer/Inner/__init__/start
_functions/helpers/something/Outer/Inner/__init__/end
```

Extensions receive a mutable `data` dict with `args`, `kwargs`, `result`, and `exception`. They may mutate inputs, short-circuit by setting `result`, or force/clear an exception.

Do not use retired flattened `_functions` folder names.

## Current Built-In Python Hook Directories

Directory-backed built-in hook points currently include:

```text
agent_init
banners
before_main_llm_call
error_format
hist_add_before
hist_add_tool_result
job_loop
message_loop_end
message_loop_prompts_after
message_loop_prompts_before
message_loop_start
monologue_end
monologue_start
process_chain_end
reasoning_stream
reasoning_stream_chunk
reasoning_stream_end
response_stream
response_stream_chunk
response_stream_end
startup_migration
system_prompt
tool_execute_after
tool_execute_before
tool_execute_error
user_message_ui
util_model_call_before
util_model_call_after
webui_ws_connect
webui_ws_disconnect
webui_ws_event
```

This list comes from the current `extensions/python/` tree. Re-check the tree before claiming the complete current set.

## Native-Turn Behaviour For Stream Hooks

When native tool calling is active (`A0_NATIVE_TOOLS=1` or a model with `a0_native_tools`), turns carry no JSON tool envelope. Extension authors must account for it:

- `response_stream` / `response_stream_chunk` / `response_stream_end` still fire, but the agent synthesizes the payload (`headline`, `tool_name: "response"`, `tool_args.text`) from the visible commentary at the normal cadence. Consumers that pattern-match on real model JSON will see only that synthesis.
- The bubble text is filtered: anything from a `{"tool_name"…` / `{"thoughts"…` start onward is dropped, and an empty derivation does not create a response log item.
- `message_loop_result` extensions must treat `llm_result.function_calls` as the completed generation. `_40_native_thoughts` fills `tool_name`/`tool_args`/`thoughts` into the generating log item and writes **commentary text** into `content`; the WebUI renders `content` verbatim, so JSON belongs in `kvps`, never in `content`.
- `tools/response.py::after_execution` always writes the answer and retitles the generating item; a plugin that replaces the `response` tool must preserve both or the step stays titled `Reasoning...`.

## WebUI Extension Points

Frontend extension files live under:

```text
extensions/webui/<point>/
plugins/<plugin>/extensions/webui/<point>/
usr/plugins/<plugin>/extensions/webui/<point>/
```

Current built-in WebUI extension directories include:

```text
fetch_api_call_after
fetch_api_call_before
get_message_handler
initFw_end
json_api_call_after
json_api_call_before
right-canvas-panels
right_canvas_register_surfaces
set_messages_after_loop
set_messages_before_loop
webui_ws_push
message_before_render
process_group_actions
chat_row_rendered
```

Plugin frontend HTML extensions should include a root Alpine scope and use `x-move-*` directives when targeting static breakpoints. JS extensions export a default function.

The `sidebar-preferences-end` HTML extension point adds controls inside the sidebar
Preferences list. Place a fragment at
`usr/plugins/<plugin>/extensions/webui/sidebar-preferences-end/<name>.html` with a
root `x-data` element containing one or more `<li>` controls. Plugins own their
state and persistence; use namespaced keys if storing browser-local preferences.
Controls inherit the sidebar preference styles and disappear when their plugin is disabled.

JavaScript extensions at `message_rendered` receive `{message, type, id, element}`
after each message render, including streaming updates. Make decoration idempotent;
the renderer may replace message contents on later updates.

`process_group_rendered` receives `{group, header, message, complete, event}` after
a group render. `event` is `created`, `updated`, or `completed`; `message` is null
for forced completion. Group DOM may be rebuilt during history paging, so each
replacement gets its own `created` event. Render hooks are awaited: plugins must
keep them fast and offload expensive work.

Additional component seams (full payload table and HTML slot inventory in
`/a0/docs/guides/webui-plugin-seams.md` and
`/a0/skills/a0-create-plugin/references/webui.md`):

- `message_before_render` receives `{message, args, cancel}` before a handler
  runs. Mutating `args.heading/content/kvps/type` changes what is drawn;
  `cancel = true` drops the entry. Use it to rewrite, filter, or annotate logs.
- `process_group_actions` receives `{group, header, actions, message, complete}`.
  `actions` is a ready `.process-group-actions` container inside the header —
  append buttons there instead of editing header markup.
- `chat_row_rendered` receives `{element, context, id}` for every sidebar chat
  row (`window.a0ChatRowRendered` in `chat-tree.html`). Keep it idempotent: rows
  re-render on list updates.

Hook cost and data-retention rules live in
`/a0/skills/a0-development/references/plugins-workflow.md` (Hook Performance
Rules, Bounded Data, Test Isolation).

Settings categories register through a JS extension in `settings_tabs_register`:
`export default store => store.registerCategory({id, label, componentPath})`.
Use a unique lowercase ID and a local plugin HTML path. Optional `icon`, `order`,
`description`, `keywords`, and `sections` participate in navigation and search.
The panel owns its own persistence; the Settings footer saves core settings only.

Model preset HTML contributions can use `model-preset-editor-utility-end`,
`model-preset-editor-options`, or `model-preset-editor-body-end`. Access the current
editable preset via `$store.modelConfig.selectedPreset`; preset save preserves
`roles`, `utility_models`, and `fallback`. Arbitrary new top-level preset fields
are not persisted. Avoid writing credentials into preset fields.

## Plugin-Facing Status Step API

Plugins and background procedures manage collapsible process steps via `agent.status_step(...)`, `context.status_step(...)`, or `helpers.status_step.StatusStep`.

- Supports `with agent.status_step(heading=...) as step:` and `async with agent.status_step(...) as step:`.
- Automatically transitions `kvps.finished` from `False` to `True` on completion, failure, or cancellation.
- Late writes after chat reset/cancellation are suppressed safely by checking log GUID invariance.
- Emits standard log types (`util`, `info`, `progress`) compatible with the WebUI and mobile connector event bridge.

## Purpose-Aware Utility Model Routing

`agent.call_utility_model(..., purpose="...")` and `get_utility_model_config(agent, purpose="...")` route utility tasks according to configured purpose.

- Presets can bind purpose-specific models via `roles: {<purpose>: ...}` (or `roles: {"utility:<purpose>": ...}`) or `utility_models: {<purpose>: ...}`.
- Unbound or unknown purposes fall back immediately to the preset's default utility model without latency or network overhead.
- Model construction follows the existing model-config path; no additional routing model calls are made.

## Verification

- Run targeted lifecycle, prompt, stream, WebSocket, or WebUI extension tests for changed hook points.
- Smoke-test startup for `agent_init`, `startup_migration`, and `system_prompt` changes when practical.
- Check the exact directory path used by `helpers.extension` before adding profile or plugin extension files.

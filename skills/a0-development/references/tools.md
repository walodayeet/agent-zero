# Tools

## Source Anchors

- Tool base class: `/a0/helpers/tool.py`
- Core tool contract: `/a0/tools/AGENTS.md`
- Tool dispatch path: `/a0/agent.py`
- Skills tool reference-file behavior: `/a0/tools/skills_tool.py`
- Example profile tool: `/a0/agents/_example/tools/example_tool.py`
- Prompt fragments: `/a0/prompts/AGENTS.md`

## Contract

All tools derive from `helpers.tool.Tool` and implement:

```python
from helpers.tool import Tool, Response

class MyTool(Tool):
    async def execute(self, **kwargs) -> Response:
        return Response(message="done", break_loop=False)
```

`Response` fields:

| Field | Meaning |
|---|---|
| `message` | Text appended as the tool result and shown back to the agent. |
| `break_loop` | `True` stops the current message loop. |
| `additional` | Optional metadata added with the tool result. |

`Tool` instances receive `agent`, `name`, `method`, `args`, `message`, and `loop_data`. Use `self.method` for method-style tools such as `skills_tool:load`.

## Locations

| Location | Use |
|---|---|
| `tools/` | Core framework tools. Use only for bundled framework behavior. |
| `plugins/<plugin>/tools/` | Bundled plugin tools. |
| `usr/plugins/<plugin>/tools/` | User plugin tools. This is the preferred place for custom plugin work. |
| `agents/<profile>/tools/` | Profile-local tools. Verify current discovery before relying on profile examples. |

Most new tools should be packaged in a plugin, not added directly to root `tools/`.

## Prompt Contract

Every tool needs an agent-facing prompt fragment so the model knows when to use it and what it accepts.

Common locations:

- Core tool prompt: `prompts/agent.system.tool.<tool_name>.md`
- Plugin tool prompt: `plugins/<plugin>/prompts/agent.system.tool.<tool_name>.md`
- User plugin prompt: `usr/plugins/<plugin>/prompts/agent.system.tool.<tool_name>.md`
- Profile override prompt: `agents/<profile>/prompts/agent.system.tool.<tool_name>.md`

When changing a tool name, argument shape, output behavior, safety rule, or `break_loop` behavior, update its prompt and tests together.

### Argument schema (native turns)

On native tool-calling turns the prose tool docs are projected out of the request; the model only sees each tool's generated function schema. `helpers/responses_tools.py::_schema_for_tool` resolves it in this order:

1. an `Input schema for tool_args:` heading followed by a JSON object inside the tool's own prompt — works for core, plugin, user-plugin and profile tools; this is the preferred way to declare arguments;
2. `BUNDLED_TOOL_PARAMETERS` in the same module, keyed by the tool implementation's repo-relative path (bundled tools only; a custom implementation shadows it);
3. otherwise a simple `args:` line or a permissive object schema.

Practical rule: give the tool a precise `Input schema for tool_args:` block. Without it the tool falls back to `BUNDLED_TOOL_PARAMETERS`, then to a single-string guess, then to a permissive `{}` — the model then invents argument names and the tool silently ignores them.

What survives on a native turn, precisely:
- **Argument docs go in the schema.** `properties[*].description` is passed through verbatim.
- **The tool description is truncated.** It is built from the first two non-heading prompt lines and capped at 240 chars (`agent.py::_compact_tool_description`), and only when the schema declares properties. Anything after those two lines is invisible to the model on native turns.

So: first two prompt lines = when/how to use the tool; schema property descriptions = every argument's meaning and accepted values.

## Progress And Interventions

- Use `await self.set_progress(...)` when progress should be visible through the tool-output update extension.
- `self.add_progress(...)` only accumulates local progress text.
- For long-running or external-result workflows, follow `tools/AGENTS.md` and use `await self.agent.handle_intervention(...)` where pause/intervention flow matters.
- Sanitize and mask secrets before logging or returning outputs.

## Core Tool DOX

Direct files under `tools/*.py` require matching `tools/*.py.dox.md`. The companion file owns purpose, arguments, output, `break_loop`, side effects, prompt contract notes, dependencies, and verification.

Plugin tool documentation belongs in that plugin's docs or DOX contract, not in root `tools/`.

## Verification

- Run targeted tests for changed tools.
- Run prompt/snapshot tests when tool instructions or output shape changes.
- For direct root tools, verify every `tools/*.py` has a matching `.py.dox.md`.
- If the tool is plugin-scoped, also run plugin-specific checks from the plugin's `AGENTS.md`.

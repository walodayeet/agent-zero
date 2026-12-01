"""Scaffold Agent Zero plugins from a JSON spec.

The point is agent ergonomics: one call produces a valid plugin tree (manifest,
capability declarations, lifecycle hooks, tool/extension/API/prompt stubs and a
test), so an agent can start from a working contract instead of re-deriving the
layout from docs each time.

Spec keys (all optional except ``name``)::

    {
      "name": "my_plugin",            # required, snake_case
      "title": "My Plugin",
      "description": "What it does.",
      "capabilities": ["fs.write.workdir", "llm.call"],
      "tools": ["my_tool"],
      "hooks": ["monologue_end", "message_loop_prompts_after"],
      "webui": ["initFw_end", "message_rendered"],
      "api": ["my_plugin_status"],
      "prompts": ["agent.system.tool.my_tool.md"],
      "settings_sections": ["external"],
      "per_project_config": false,
      "per_agent_config": false,
      "target": "usr"                # "usr" (default) or "bundled"
    }

Tool stubs get a matching ``prompts/agent.system.tool.<name>.md`` because native
tool schemas and the non-native prompt both derive from it.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,48}$")
CAPABILITIES = {
    "tools.override",
    "llm.call",
    "llm.provider_override",
    "llm.model_override",
    "secrets.read",
    "secrets.write",
    "fs.write.workdir",
    "fs.write.any",
    "subprocess",
    "webui.inject",
    "history.mutate",
}
HOOK_RE = re.compile(r"^[a-z][a-z0-9_]*$")
SAFE_FILE_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _validate(spec: dict[str, Any]) -> dict[str, Any]:
    name = str(spec.get("name") or "").strip()
    if not NAME_RE.match(name):
        raise ValueError("plugin name must be snake_case, 2-49 chars, starting with a letter")
    target = str(spec.get("target") or "usr").strip().lower()
    if target not in {"usr", "bundled"}:
        raise ValueError("target must be 'usr' or 'bundled'")

    capabilities = [str(item).strip() for item in spec.get("capabilities") or [] if str(item).strip()]
    unknown = [item for item in capabilities if item not in CAPABILITIES]
    if unknown:
        raise ValueError(f"unknown capabilities: {', '.join(unknown)}")

    def names(key: str) -> list[str]:
        raw = spec.get(key) or []
        if isinstance(raw, str):
            raw = [raw]
        out: list[str] = []
        for item in raw:
            value = str(item).strip()
            if not value:
                continue
            if key == "prompts":
                if not SAFE_FILE_RE.match(value):
                    raise ValueError(f"invalid prompt file name: {value}")
            elif not SAFE_FILE_RE.match(value):
                raise ValueError(f"invalid {key} entry: {value}")
            out.append(value)
        return out

    hooks = names("hooks")
    for hook in hooks:
        if not HOOK_RE.match(hook):
            raise ValueError(f"invalid hook point: {hook}")

    tools = names("tools")
    prompts = names("prompts")
    for tool in tools:
        prompt = f"agent.system.tool.{tool}.md"
        if prompt not in prompts:
            prompts.append(prompt)

    return {
        "name": name,
        "title": str(spec.get("title") or name.replace("_", " ").title()),
        "description": str(spec.get("description") or f"{name} plugin."),
        "capabilities": capabilities,
        "tools": tools,
        "hooks": hooks,
        "webui": names("webui"),
        "api": names("api"),
        "prompts": prompts,
        "settings_sections": names("settings_sections"),
        "per_project_config": bool(spec.get("per_project_config", False)),
        "per_agent_config": bool(spec.get("per_agent_config", False)),
        "target": target,
    }


def _manifest(spec: dict[str, Any]) -> str:
    lines = [
        f"name: {spec['name']}",
        f"title: {spec['title']}",
        f"description: >-",
        f"  {spec['description']}",
        f"version: 0.1.0",
        "settings_sections:" + ("" if spec["settings_sections"] else " []"),
    ]
    for section in spec["settings_sections"]:
        lines.append(f"  - {section}")
    lines += [
        f"per_project_config: {str(spec['per_project_config']).lower()}",
        f"per_agent_config: {str(spec['per_agent_config']).lower()}",
        "capabilities:" + ("" if spec["capabilities"] else " []"),
    ]
    for capability in spec["capabilities"]:
        lines.append(f"  - {capability}")
    return "\n".join(lines) + "\n"


def _tool_stub(spec: dict[str, Any], tool: str) -> str:
    class_name = "".join(part.capitalize() for part in tool.split("_")) + "Tool"
    return f'''"""``{tool}`` tool for the {spec['name']} plugin."""

from helpers.tool import Response, Tool


class {class_name}(Tool):
    async def execute(self, **kwargs):
        text = str(self.args.get("text") or kwargs.get("text") or "").strip()
        if not text:
            return Response(message="Error: text argument is required")
        return Response(message=text)
'''


def _tool_prompt(spec: dict[str, Any], tool: str) -> str:
    return f'''### {tool}
{spec['description']}

args:
- `text`: the input for this tool

usage:
```json
{{"thoughts": ["...", "..."], "headline": "Running {tool}", "tool_name": "{tool}", "tool_args": {{"text": "example"}}}}
```
'''


def _hook_stub(spec: dict[str, Any], hook: str, index: int) -> str:
    class_name = "".join(part.capitalize() for part in spec["name"].split("_")) + "Hook"
    return f'''"""``{hook}`` extension for the {spec['name']} plugin."""

from helpers.extension import Extension


class {class_name}(Extension):
    async def execute(self, **kwargs):
        # Keep this cheap: it runs on the agent's hot path. Capability-gated
        # side effects must be declared in plugin.yaml ``capabilities``.
        return None
'''


def _webui_stub(spec: dict[str, Any], seam: str) -> str:
    return f'''// WebUI seam ``{seam}`` for the {spec['name']} plugin.
// Reference: docs/guides/webui-plugin-seams.md
export default function (extData) {{
  // Mutate only the payload you are given; never re-render core components.
  return undefined;
}}
'''


def _api_stub(spec: dict[str, Any], api: str) -> str:
    return f'''from helpers.api import ApiHandler, Input, Output, Request


class Api(ApiHandler):
    async def process(self, input: Input, request: Request) -> Output:
        return {{"ok": True, "plugin": "{spec['name']}"}}
'''


def _readme(spec: dict[str, Any]) -> str:
    caps = ", ".join(f"`{item}`" for item in spec["capabilities"]) or "none"
    return f'''# {spec['title']}

{spec['description']}

Capabilities declared: {caps}

## Layout

- `plugin.yaml` — manifest, including capability declarations
- `hooks.py` — install / uninstall lifecycle
- `default_config.yaml` — plugin settings defaults
- generated stubs for tools, extensions, WebUI seams, API handlers, prompts

## Verify

```bash
pytest tests/test_{spec['name']}.py -q
```
'''


def _test_stub(spec: dict[str, Any]) -> str:
    return f'''"""Smoke test for the {spec['name']} plugin scaffold."""

from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "{spec['name']}"


def test_manifest_declares_capabilities():
    text = (PLUGIN / "plugin.yaml").read_text(encoding="utf-8")
    assert "name: {spec['name']}" in text
    assert "capabilities:" in text
'''


def _hooks_py(spec: dict[str, Any]) -> str:
    return f'''"""Lifecycle for the {spec['name']} plugin (install / update / uninstall)."""


def install():
    """Prepare dependencies and initialize the plugin. Safe to rerun."""
    return None


def pre_update():
    """Stop plugin-owned processes or prepare state before an update."""
    return None


def uninstall():
    """Remove plugin-owned registrations, processes and dependencies."""
    return None
'''


def scaffold(spec: dict[str, Any], *, root: str | Path | None = None, force: bool = False) -> dict[str, Any]:
    from helpers import files

    spec = _validate(spec)
    if root is None:
        root = files.get_abs_path("usr", "plugins") if spec["target"] == "usr" else files.get_abs_path("plugins")
    plugin_dir = Path(root) / spec["name"]
    if plugin_dir.exists() and any(plugin_dir.iterdir()) and not force:
        raise FileExistsError(f"plugin directory already exists and is not empty: {plugin_dir}")
    plugin_dir.mkdir(parents=True, exist_ok=True)

    created: list[str] = []

    def write(relative: str, content: str) -> None:
        path = plugin_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and not force:
            return
        path.write_text(content, encoding="utf-8")
        created.append(str(path))

    write("plugin.yaml", _manifest(spec))
    write("default_config.yaml", "# Defaults for this plugin. Never put real secrets here.\n")
    write("hooks.py", _hooks_py(spec))
    write("README.md", _readme(spec))
    write(f"tests/test_{spec['name']}.py", _test_stub(spec))

    for tool in spec["tools"]:
        write(f"tools/{tool}.py", _tool_stub(spec, tool))
    for index, hook in enumerate(spec["hooks"], start=1):
        write(
            f"extensions/python/{hook}/_{index * 10:02d}_{spec['name']}.py",
            _hook_stub(spec, hook, index),
        )
    for seam in spec["webui"]:
        write(f"extensions/webui/{seam}/{spec['name']}.js", _webui_stub(spec, seam))
    for api in spec["api"]:
        write(f"api/{api}.py", _api_stub(spec, api))
    for prompt in spec["prompts"]:
        if prompt.startswith("agent.system.tool."):
            tool_name = prompt[len("agent.system.tool."):-len(".md")]
            write(f"prompts/{prompt}", _tool_prompt(spec, tool_name))
        else:
            write(f"prompts/{prompt}", f"# {spec['title']}\n\n{spec['description']}\n")

    return {
        "ok": True,
        "plugin": spec["name"],
        "target": spec["target"],
        "plugin_dir": str(plugin_dir),
        "capabilities": spec["capabilities"],
        "created": created,
    }

import os
from typing import Any

from helpers import responses_tools
from helpers.extension import Extension, extensible
from helpers import files, subagents, tool_policy
from helpers.print_style import PrintStyle
from agent import Agent, LoopData


TOOL_KWARGS_KEY = "_tool_prompt_kwargs"


class ToolsPrompt(Extension):

    async def execute(
        self,
        system_prompt: list[str] = [],
        loop_data: LoopData = LoopData(),
        **kwargs: Any,
    ):
        if not self.agent:
            return
        prompt = await build_prompt(self.agent)
        system_prompt.append(prompt)
        responses_tools.register_prompt(self.agent, loop_data, "tools", prompt)


@extensible
async def build_prompt(agent: Agent) -> str:
    # collect tool files from all prompt directories
    prompt_dirs = subagents.get_paths(agent, "prompts")
    tool_files = files.get_unique_filenames_in_dirs(
        prompt_dirs, "agent.system.tool.*.md"
    )

    # per-file kwargs registered by plugin config extensions (e.g. _09_text_editor_config)
    all_tool_kwargs: dict[str, dict[str, Any]] = agent.get_data(TOOL_KWARGS_KEY) or {}

    tool_prompts: list[tuple[str, str]] = []
    for tool_file in tool_files:
        try:
            basename = os.path.basename(tool_file)
            extra = all_tool_kwargs.get(basename, {})
            tool = agent.read_prompt(basename, **extra)
            tool_prompts.append((basename, tool))
        except Exception as e:
            PrintStyle().error(f"Error loading tool '{tool_file}': {e}")

    tools = [
        tool
        for tool in tool_policy.filter_tool_prompts(agent, tool_prompts)
        if tool
    ]
    # Prompt budget: verbose tool docs (long envelopes/examples) dominate every
    # model call. Keep the contract, trim trailing prose/examples.
    if os.environ.get("A0_COMPACT_TOOLS", "0") == "1":
        limit = int(os.environ.get("A0_COMPACT_TOOLS_LIMIT", "600") or "600")
        exempt = set(
            (
                os.environ.get(
                    "A0_COMPACT_TOOLS_EXEMPT",
                    "response,code_execution_tool,parallel,task,subagent",
                )
                or ""
            ).split(",")
        )
        tools = [
            doc if _doc_is_exempt(doc, exempt) else _compact_tool_doc(doc, limit)
            for doc in tools
        ]
    tools_str = "\n\n".join(tools)
    prompt = agent.read_prompt("agent.system.tools.md", tools=tools_str)

    # vision support
    from plugins._model_config.helpers.model_config import (
        get_chat_model_config,
        get_vision_model_config,
    )

    chat_cfg = get_chat_model_config(agent)
    if get_vision_model_config(agent) or chat_cfg.get("vision", False):
        prompt += "\n\n" + agent.read_prompt("agent.system.tools_vision.md")

    return prompt


def _doc_is_exempt(doc: str, exempt: set[str]) -> bool:
    head = doc.lstrip().splitlines()[0] if doc.strip() else ""
    for name in exempt:
        if head.startswith(f"### {name}") or head.startswith(f"# {name}"):
            return True
    return False


def _compact_tool_doc(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text.rfind("\n\n", 0, limit)
    if cut < limit // 2:
        cut = limit
    return text[:cut].rstrip() + "\n... (examples truncated)"

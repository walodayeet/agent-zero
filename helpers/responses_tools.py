from __future__ import annotations

import hashlib
import json
import os
import re
from copy import deepcopy
from typing import Any

from helpers import extract_tools, files, skill_tools, subagents, tool_policy


FUNCTION_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TOOL_NAME_EXAMPLE_PATTERN = re.compile(
    r"""["']tool_name["']\s*:\s*["']([A-Za-z0-9_-]{1,64})["']"""
)
# The same field, but for docs that dispatch through a `tool:action` suffix.
# Kept separate so `_tool_name_from_prompt` cannot pick up a compound name that
# is not an importable module (the suffix carries the action, not the tool).
TOOL_NAME_ACTION_EXAMPLE_PATTERN = re.compile(
    r"""["']tool_name["']\s*:\s*["']([A-Za-z0-9_-]{1,64}):([A-Za-z0-9_-]{1,64})["']"""
)
TOOL_HEADING_PATTERN = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*$", re.MULTILINE)
TOOL_DECLARATION_PATTERN = re.compile(
    r"^\s*-\s+`([A-Za-z0-9_-]{1,64})`:\s+(args?\b.*)$",
    re.IGNORECASE | re.MULTILINE,
)
SIMPLE_ARGS_PATTERN = re.compile(
    r"^\s*args?:\s*`([A-Za-z_][A-Za-z0-9_-]*)`\s*$",
    re.IGNORECASE | re.MULTILINE,
)
TOOL_PROMPT_PREFIX = "agent.system.tool."
TOOL_PROMPT_SUFFIX = ".md"
TOOL_PROMPT_KWARGS_KEY = "_tool_prompt_kwargs"
# Raw tool docs read by the system-prompt build this turn, reused by
# `_local_tool_prompts` so the files are not enumerated and read twice.
TOOL_PROMPT_TEXT_KEY = "_tool_prompt_text"
# Only the first `_compact_tools_limit()` chars of a non-exempt tool description
# reach the model, so parsing further JSON examples is discarded work.
_COMPACT_PARSE_CHARS = 1200
FENCED_EXAMPLE_PATTERN = re.compile(
    r"^[ \t]*(?P<fence>`{3,}|~{3,})(?P<language>[^\r\n]*)\r?\n"
    r"(?P<body>.*?)^[ \t]*(?P=fence)[ \t]*(?:\r?\n|$)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)

# Canonical arguments for the resolved bundled implementations, not tool-name aliases.
BUNDLED_TOOL_PARAMETERS: dict[str, dict[str, Any]] = {
    "tools/response.py": {
        "text": {"type": "string", "minLength": 1},
    },
    "tools/vision_load.py": {
        "destination": {"type": "string"},
        "paths": {"type": "array", "items": {"type": "string"}},
        "query": {"type": "string"},
    },
    "plugins/_wait/tools/wait.py": {
        "seconds": {"type": "number"},
        "minutes": {"type": "number"},
        "hours": {"type": "number"},
        "days": {"type": "number"},
        "until": {"type": "string"},
    },
    "plugins/_notify_user/tools/notify_user.py": {
        "message": {"type": "string"},
        "title": {"type": "string"},
        "detail": {"type": "string"},
        "type": {"type": "string", "enum": ["info", "success", "warning", "error", "progress"]},
        "priority": {"type": "string", "enum": ["normal", "high"]},
    },
    "tools/call_subordinate.py": {
        "message": {"type": "string"},
        "profile": {"type": "string"},
        "name": {"type": "string"},
        "reset": {"type": "boolean"},
        "context_id": {"type": "string"},
        "attachments": {"type": "array", "items": {"type": "string"}},
        # Background delegation; results are collected with the `task` tool.
        "wait": {"type": "boolean"},
    },
    "tools/skills_tool.py": {
        "action": {"type": "string", "enum": ["list", "search", "load", "read_file"]},
        "query": {"type": "string"},
        "skill_name": {"type": "string"},
        "file_path": {"type": "string"},
    },
    "plugins/_code_execution/tools/code_execution_tool.py": {
        "destination": {"type": "string"},
        "reason": {"type": "string"},
        "runtime": {"type": "string", "enum": ["terminal", "python", "nodejs", "output", "reset"]},
        "code": {"type": "string"},
        "session": {"type": "integer"},
        "reset": {"type": "boolean"},
        # Background start; results are collected with the `task` tool.
        "wait": {"type": "boolean"},
        "background": {"type": "boolean"},
    },
    "plugins/_code_execution/tools/input.py": {
        "destination": {"type": "string"},
        "keyboard": {"type": "string"},
        "session": {"type": "integer"},
    },
    "plugins/_text_editor/tools/text_editor.py": {
        "action": {"type": "string", "enum": ["read", "write", "patch"]},
        "destination": {"type": "string"},
        "path": {"type": "string"},
        "content": {"type": "string"},
        "line_from": {"type": "integer"},
        "line_to": {"type": "integer"},
        "edits": {"type": "array", "items": {"type": "object"}},
        "patch_text": {"type": "string"},
        "old_text": {"type": "string"},
        "new_text": {"type": "string"},
        "open_in_canvas": {"type": "boolean"},
    },
    "plugins/_memory/tools/memory.py": {
        "action": {"type": "string", "enum": ["load", "save", "delete", "forget"]},
        "query": {"type": "string"},
        "text": {"type": "string"},
        "ids": {"type": "string"},
        "area": {"type": "string"},
        "threshold": {"type": "number"},
        "limit": {"type": "integer"},
        "filter": {"type": "string"},
    },
    "plugins/_memory/tools/memory_save.py": {
        "text": {"type": "string"},
        "ids": {"type": "string"},
        "area": {"type": "string"},
        "threshold": {"type": "number"},
        "limit": {"type": "integer"},
        "filter": {"type": "string"},
    },
    "plugins/_behavior_adjustment/tools/behavior_adjustment.py": {"adjustments": {"type": "string"}},
    "tools/task.py": {
        "action": {
            "type": "string",
            "enum": ["start", "status", "logs", "await", "collect", "cancel", "list"],
            "description": "start needs tool_name and tool_args; await waits without cancelling; collect returns finished tasks",
        },
        "tool_name": {"type": "string"},
        "tool_args": {"type": "object", "additionalProperties": True},
        "task_id": {"type": "string"},
        "task_ids": {"type": "array", "items": {"type": "string"}},
        "timeout": {"type": "number"},
        "tail": {"type": "integer"},
    },
    "tools/parallel.py": {
        "tool_calls": {
            "type": "array",
            "description": "Independent calls: each has tool_name and tool_args; optional id and depends_on. Never nest parallel or include task, response, or goal.",
            "items": {"type": "object", "properties": {
                "tool_name": {"type": "string"},
                "tool_args": {"type": "object", "additionalProperties": True},
                "id": {"type": "string"},
                "depends_on": {"description": "Call id or index, or an array of ids and indices."},
            }, "additionalProperties": True},
        },
        "job_ids": {"type": "array", "items": {"type": "string"}},
        "wait": {"type": "boolean", "description": "Default true; false starts background jobs for later await or collect."},
        "action": {"type": "string", "enum": ["start", "await", "collect", "cancel"]},
        "timeout": {"type": "number"},
    },
    "tools/response.py": {"text": {"type": "string"}},
    "plugins/_goal/tools/goal.py": {
        "action": {"type": "string", "enum": ["get", "create", "update"]},
        "objective": {"type": "string"},
        "status": {"type": "string", "enum": ["complete", "blocked"]},
        "note": {"type": "string"},
        "token_budget": {"type": "integer", "minimum": 1},
    },
}


def register_prompt(agent: Any, loop_data: Any, section: str, prompt: str) -> None:
    """Record request-only alternatives without changing the rendered text prompt."""
    replacements = loop_data.params_temporary.setdefault("responses_prompt_replacements", {})
    if section == "main":
        communication = agent.read_prompt("agent.system.main.communication.md")
        if communication in prompt:
            replacements[communication] = agent.read_prompt("agent.system.main.communication.native.md")
    elif section == "tools":
        replacements[prompt] = ""
    elif section == "mcp" and prompt:
        from helpers.mcp_handler import MCPConfig

        servers = MCPConfig.get_for_agent(agent).get_tools_prompt(agent=agent, include_tools=False)
        replacements[prompt] = agent.read_prompt("agent.system.mcp_tools.native.md", tools=servers) if servers else ""


TOOL_SCHEMA_CACHE_KEY = "_a0_function_tools_cache"
_GLOBAL_TOOL_CACHE: dict[tuple, tuple[list[dict[str, Any]], dict[str, str]]] = {}


def clear_tool_cache() -> None:
    _GLOBAL_TOOL_CACHE.clear()


def _global_tool_cache_enabled() -> bool:
    import os

    return (os.environ.get("A0_PROMPT_CACHE", "1") or "1").strip() != "0"


def _tool_schema_signature(agent: Any, policy: Any = None) -> tuple:
    """Cheap fingerprint of every input the tool schemas are derived from.

    Rebuilding the schemas costs ~0.5 s per model call (69 tools, prompt files
    re-read, path resolution per tool). Stats + policy text is ~5 ms and still
    catches prompt edits, plugin prompt changes and policy/tool edits.
    """
    prompt_dirs = subagents.get_paths(agent, "prompts")
    tool_files = files.get_unique_filenames_in_dirs(
        prompt_dirs, f"{TOOL_PROMPT_PREFIX}*{TOOL_PROMPT_SUFFIX}"
    )
    stats: list[tuple[str, int, int]] = []
    for path in tool_files:
        try:
            st = os.stat(path)
            stats.append((path, st.st_mtime_ns, st.st_size))
        except OSError:
            stats.append((path, 0, 0))
    get_data = getattr(agent, "get_data", None)
    tool_kwargs = get_data(TOOL_PROMPT_KWARGS_KEY) if callable(get_data) else {}
    if policy is None:
        policy = tool_policy.get_policy(agent)
    mcp_names = tuple(sorted(str(name) for name, _ in _mcp_tools(agent)))
    model_key = ""
    try:
        from plugins._model_config.helpers.model_config import get_chat_model_config, get_vision_model_config

        cfg = get_chat_model_config(agent) or {}
        model_key = repr(
            (
                cfg.get("provider"),
                cfg.get("model") or cfg.get("name"),
                bool(get_vision_model_config(agent) or cfg.get("vision")),
            )
        )
    except Exception:
        model_key = ""
    # Resolved model name is deliberately absent: get_chat_model() costs ~39 ms
    # per call and a model switch re-enters the agent turn before the cached
    # schemas matter (vision tool membership is the only model-derived field).
    return (tuple(stats), repr(tool_kwargs), repr(policy), mcp_names, model_key)


def _turn_signature(agent: Any, policy: Any) -> tuple:
    """`_tool_schema_signature` memoized for one turn.

    The signature costs ~28 ms warm (path stats + model-config read) and is
    asked for on every model call. Prompt input metadata is stable within a
    turn, but the effective policy may change between iterations. Skill-backed
    declarations are evaluated separately for each schema build.
    """
    from helpers.mcp_handler import mcp_definition_generation
    from helpers.projects import get_context_project_name

    generation = mcp_definition_generation()
    context = getattr(agent, "context", None)
    project = get_context_project_name(context) if context is not None else ""
    profile = getattr(getattr(agent, "config", None), "profile", "")
    token = getattr(agent, "_turn_started", None)
    if token is None:
        return (*_tool_schema_signature(agent, policy), generation, project, profile)
    memo = getattr(agent, "_a0_tool_schema_signature", None)
    if (isinstance(memo, dict) and memo.get("token") == token
            and memo.get("policy") == policy and memo.get("mcp_generation") == generation
            and memo.get("project") == project and memo.get("profile") == profile):
        return memo["signature"]
    signature = (*_tool_schema_signature(agent, policy), generation, project, profile)
    try:
        agent._a0_tool_schema_signature = {"token": token, "policy": policy, "mcp_generation": generation, "project": project, "profile": profile, "signature": signature}
    except Exception:
        pass
    return signature


def build_responses_function_tools(agent: Any) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Build Responses function tools from available implementations and prompt/MCP schemas."""

    # The system-prompt build resolves the same path sets under `path_scope`, and
    # the process-wide `PATHS_CACHE_AREA` is deliberately disabled. This build runs
    # AFTER `prepare_prompt` returns, so the scope had closed and every one of its
    # ~124 `get_paths` calls re-walked the filesystem (measured: 74 repeats of
    # `('prompts', '*')`). Opening the existing scope here is the same mechanism the
    # prompt build uses, so it adds no new cache and no new staleness surface.
    from helpers import subagents as _subagents

    with _subagents.path_scope():
        return _build_responses_function_tools_inner(agent)


def _build_responses_function_tools_inner(agent: Any) -> tuple[list[dict[str, Any]], dict[str, str]]:
    cache = getattr(agent, "data", None)
    policy = tool_policy.get_policy(agent)
    skill_definitions = {
        name: definition
        for name in skill_tools.registered(agent)
        if (definition := tool_policy.resolve_tool(agent, name, _policy=policy).skill_definition)
    }
    signature = (*_turn_signature(agent, policy), repr(skill_definitions))
    if isinstance(cache, dict):
        cached = cache.get(TOOL_SCHEMA_CACHE_KEY)
        if cached and cached[0] == signature:
            return deepcopy(cached[1]), dict(cached[2])
    global_hit = _GLOBAL_TOOL_CACHE.get(signature) if _global_tool_cache_enabled() else None
    if global_hit is not None:
        if isinstance(cache, dict):
            cache[TOOL_SCHEMA_CACHE_KEY] = (signature, global_hit[0], global_hit[1])
        return deepcopy(global_hit[0]), dict(global_hit[1])

    tools: list[dict[str, Any]] = []
    name_map: dict[str, str] = {}

    local_prompts = _local_tool_prompts(agent)
    action_enums: dict[str, list[str]] = {}
    descriptions = tool_policy.filter_tool_prompts(
        agent,
        [(f"{TOOL_PROMPT_PREFIX}{name}{TOOL_PROMPT_SUFFIX}", prompt) for name, prompt in local_prompts],
        _policy=policy,
        action_enums=action_enums,
    )
    for (tool_name, prompt), description in zip(local_prompts, descriptions):
        if not tool_policy.resolve_tool(agent, tool_name, _policy=policy).allowed:
            continue
        native_name = _native_tool_name(tool_name)
        name_map[native_name] = tool_name
        parameters = _schema_for_tool(agent, tool_name, prompt)
        if spec := tool_policy.get_tool_actions(agent, tool_name):
            actions = action_enums.get(tool_name)
            if actions is None:
                actions = tool_policy.allowed_tool_actions(agent, tool_name, _policy=policy)
            if actions is not None:
                parameters.setdefault("properties", {})[spec.argument] = {
                    "type": "string", "enum": actions
                }
        compactable = _compact_tools_enabled() and tool_name not in _compact_tools_exempt()
        if compactable:
            # The description is truncated to `_compact_tools_limit()` (600) anyway,
            # so parsing JSON examples past that point is discarded work. Whole
            # `arguments_examples` costs ~374 ms of a ~1 ms-cached build; slicing
            # non-exempt docs saves ~80 ms of it (measured with the unit's env:
            # 442 ms full vs 362 ms sliced, n=4x2). Parser input drops 95,594 ->
            # 68,080 chars. Byte-identical output verified under
            # `A0_COMPACT_TOOLS=1`; that holds because no JSON example straddles
            # the 600-char truncation point in the current docs, which is a
            # data-dependent property of these prompts, re-check if they change.
            # `_turn_signature` memoizes the whole build per turn, so this is a
            # once-per-turn saving.
            description = description[: _COMPACT_PARSE_CHARS]
        schema_description = _native_tool_description(description, tool_name)
        if compactable:
            schema_description = _compact_schema_description(
                schema_description, _compact_tools_limit()
            )
        tools.append(
            {
                "type": "function",
                "name": native_name,
                "strict": False,
                "description": schema_description,
                "parameters": parameters,
            }
        )

    for name, (description, parameters) in skill_definitions.items():
        native_name = _native_tool_name(name)
        if native_name in name_map:
            continue
        name_map[native_name] = name
        tools.append({
            "type": "function", "name": native_name, "strict": False,
            "description": description,
            "parameters": _with_allowed_actions(agent, name, _schema_from_any(parameters), policy),
        })

    for tool_name, tool in _mcp_tools(agent):
        if not tool_policy.resolve_tool(
            agent,
            tool_name,
            canonical_id=tool_policy.canonical_mcp_id(tool_name),
            _policy=policy,
        ).allowed:
            continue
        native_name = _native_tool_name(tool_name)
        name_map[native_name] = tool_name
        tools.append(
            {
                "type": "function",
                "name": native_name,
                "strict": False,
                "description": str(tool.get("description") or tool_name),
                "parameters": _schema_from_any(tool.get("input_schema")),
            }
        )

    tools = _dedupe_tools(tools)
    if isinstance(cache, dict):
        cache[TOOL_SCHEMA_CACHE_KEY] = (signature, tools, name_map)
    if _global_tool_cache_enabled():
        if len(_GLOBAL_TOOL_CACHE) > 8:
            _GLOBAL_TOOL_CACHE.clear()
        _GLOBAL_TOOL_CACHE[signature] = (tools, name_map)
    return deepcopy(tools), dict(name_map)


def _with_allowed_actions(agent, name, schema, policy, actions=None):
    spec = tool_policy.get_tool_actions(agent, name)
    if spec is None:
        return schema
    if actions is None:
        actions = tool_policy.allowed_tool_actions(agent, name, _policy=policy)
    if actions is None:
        return schema
    properties = dict(schema.get("properties", {}))
    properties[spec.argument] = {"type": "string", "enum": actions}
    return {**schema, "properties": properties}


def original_tool_name(native_name: str, name_map: dict[str, str] | None) -> str:
    if not name_map:
        return native_name
    return name_map.get(native_name, native_name)


def project_system_prompt(
    items: list[dict[str, Any]], replacements: dict[str, str] | None,
) -> list[dict[str, Any]]:
    if not replacements:
        return items
    pairs = []
    for source, target in replacements.items():
        source = files.remove_code_fences(source, language="json")
        if source.strip():
            pairs.append((source, files.remove_code_fences(target, language="json")))
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)

    def replace(text: str) -> str:
        for source, target in pairs:
            text = text.replace(source, target)
        return text

    projected = deepcopy(items)
    for item in projected:
        if item.get("role") not in {"system", "developer"}:
            continue
        content = item.get("content")
        if isinstance(content, str):
            item["content"] = replace(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    block["text"] = replace(block["text"])
    return projected


def _local_tool_prompts(agent: Any) -> list[tuple[str, str]]:
    get_data = getattr(agent, "get_data", None)
    tool_kwargs = get_data(TOOL_PROMPT_KWARGS_KEY) if callable(get_data) else {}
    tool_kwargs = tool_kwargs if isinstance(tool_kwargs, dict) else {}

    # The system-prompt build already read every tool doc this turn
    # (`extensions/python/system_prompt/_11_tools_prompt.build_prompt`). Reusing
    # it skips the second enumeration plus one `read_prompt` per file, which
    # re-resolves `subagents.get_paths` through the subagent path stack.
    cached = get_data(TOOL_PROMPT_TEXT_KEY) if callable(get_data) else None
    cached_texts = None
    if isinstance(cached, dict) and cached.get("token") == getattr(agent, "_turn_started", None):
        # Token-gated: `agent.data` outlives a turn, so an untagged cache would
        # serve a previous turn's docs after a prompt edit.
        cached_texts = cached.get("texts")
    # The published map can be a SUBSET: `build_prompt` publishes what it read
    # before filtering, but a plugin can register additional tool docs later, and
    # `read_prompt` formats with different kwargs. So use the cache as a hint and
    # fall back to reading whatever it does not cover -- never drop a tool.
    cached_texts = cached_texts if isinstance(cached_texts, dict) else {}

    prompt_dirs = subagents.get_paths(agent, "prompts")
    tool_files = files.get_unique_filenames_in_dirs(
        prompt_dirs, f"{TOOL_PROMPT_PREFIX}*{TOOL_PROMPT_SUFFIX}"
    )
    known_tool_names = _known_tool_names(agent)
    result = []
    for tool_file in tool_files:
        basename = os.path.basename(tool_file)
        fallback_name = _tool_name_from_prompt_basename(basename)
        if not fallback_name:
            continue
        prompt = cached_texts.get(basename)
        if prompt is None:
            try:
                prompt = agent.read_prompt(basename, **tool_kwargs.get(basename, {}))
            except Exception:
                try:
                    prompt = files.read_file(tool_file)
                except Exception:
                    prompt = ""
        for tool_name in _tool_names_from_prompt(
            prompt, fallback=fallback_name, known=known_tool_names
        ):
            if _include_local_tool_prompt(agent, tool_name):
                result.append((tool_name, prompt))

    vision_prompt = _vision_tool_prompt(agent)
    if vision_prompt:
        result.append(("vision_load", vision_prompt))
    return result


def _vision_tool_prompt(agent: Any) -> str:
    try:
        from plugins._model_config.helpers.model_config import (
            get_chat_model_config,
            get_vision_model_config,
        )

        if not (
            get_vision_model_config(agent)
            or get_chat_model_config(agent).get("vision", False)
        ):
            return ""
        return agent.read_prompt("agent.system.tools_vision.md")
    except Exception:
        return ""


def _include_local_tool_prompt(agent: Any, tool_name: str) -> bool:
    try:
        from plugins._a0_connector.helpers.remote_tool_prompts import (
            should_include_remote_tool_prompt,
        )
    except Exception:
        return True

    return should_include_remote_tool_prompt(agent, tool_name)


def _mcp_tools(agent: Any) -> list[tuple[str, dict[str, Any]]]:
    try:
        import helpers.mcp_handler as mcp_helper

        raw_tools = mcp_helper.MCPConfig.get_for_agent(agent).get_tools()
    except Exception:
        return []

    result: list[tuple[str, dict[str, Any]]] = []
    for entry in raw_tools or []:
        if not isinstance(entry, dict):
            continue
        for tool_name, tool in entry.items():
            if isinstance(tool, dict):
                result.append((str(tool_name), tool))
    return result


def _known_tool_names(agent: Any) -> set[str]:
    """Names of every importable tool module for this agent, or empty if unknown."""
    key = "_a0_known_tool_names"
    cache = getattr(agent, "data", None)
    token = getattr(agent, "_turn_started", None)
    if isinstance(cache, dict):
        hit = cache.get(key)
        if isinstance(hit, dict) and hit.get("token") == token:
            return hit.get("names") or set()
    names: set[str] = set()
    try:
        for tool_dir in subagents.get_paths(agent, "tools"):
            try:
                entries = os.listdir(tool_dir)
            except OSError:
                continue
            names.update(
                entry[:-3] for entry in entries if entry.endswith(".py")
            )
    except Exception:
        names = set()
    if isinstance(cache, dict):
        cache[key] = {"token": token, "names": names}
    return names


def _tool_name_from_prompt_basename(basename: str) -> str:
    if not basename.startswith(TOOL_PROMPT_PREFIX) or not basename.endswith(
        TOOL_PROMPT_SUFFIX
    ):
        return ""
    name = basename[len(TOOL_PROMPT_PREFIX) : -len(TOOL_PROMPT_SUFFIX)]
    if not name or name in {"tools", "tools_vision"}:
        return ""
    return name


def _tool_name_from_prompt(prompt: str, *, fallback: str) -> str:
    for match in TOOL_NAME_EXAMPLE_PATTERN.finditer(prompt or ""):
        name = match.group(1).strip()
        if FUNCTION_NAME_PATTERN.fullmatch(name):
            return name

    for match in TOOL_HEADING_PATTERN.finditer(prompt or ""):
        name = _tool_name_from_heading(match.group(1))
        if name:
            return name

    return fallback


def _tool_names_from_prompt(
    prompt: str, *, fallback: str, known: set[str] | None = None
) -> list[str]:
    declarations = [
        match.group(1) for match in TOOL_DECLARATION_PATTERN.finditer(prompt or "")
    ]
    if declarations:
        return list(dict.fromkeys(declarations))
    name = _tool_name_from_prompt(prompt, fallback=fallback)
    if known is not None and name != fallback and name not in known and fallback in known:
        # A prose heading ("## Creating Tasks") is not the tool's name; only a
        # heading whose token matches the implementation file is. When the
        # heading name has no tool module but the basename does, the basename is
        # the real name the dispatcher resolves. Otherwise leave it alone: an
        # unknown name may be a remote/MCP tool, not a local module.
        return [fallback]
    return [name]


def _tool_name_from_heading(heading: str) -> str:
    token = (heading or "").strip().split(None, 1)[0] if heading else ""
    name = token.strip("`'\" :")
    if FUNCTION_NAME_PATTERN.fullmatch(name):
        return name
    return ""


def _native_tool_name(tool_name: str) -> str:
    if FUNCTION_NAME_PATTERN.fullmatch(tool_name):
        return tool_name
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", tool_name).strip("_")
    digest = hashlib.sha1(tool_name.encode("utf-8")).hexdigest()[:8]
    native = f"{slug[:52]}_{digest}" if slug else f"a0_tool_{digest}"
    return native[:64]


def _schema_from_prompt(prompt: str) -> dict[str, Any]:
    schema = _schema_from_embedded_json(prompt)
    if schema:
        return schema
    match = SIMPLE_ARGS_PATTERN.search(prompt or "")
    if match:
        return {
            "type": "object",
            "properties": {match.group(1): {"type": "string"}},
            "additionalProperties": True,
        }
    return _permissive_schema()


def _resolve_tool_file(agent: Any, tool_name: str) -> str | None:
    """First existing `tools/<tool_name>.py`, reusing the per-turn dir list.

    `subagents.get_paths(agent, "tools", "<name>.py")` re-resolves the whole
    directory stack and stats a candidate for every tool; the schema build asks
    once per tool, so each key is unique and `path_scope` cannot collapse them
    (measured 48 disk-backed misses, ~82 ms per build). `tool_policy._tool_dirs`
    already memoizes that list per turn for exactly this reason, so scan it
    directly: one `exists` per directory instead of a full path-stack walk.
    Verified to return the same first existing path as `get_paths` for all 68
    tool docs.
    """
    try:
        dirs = tool_policy._tool_dirs(agent)
    except Exception:
        dirs = ()
    if dirs:
        filename = tool_name + ".py"
        for base in dirs:
            candidate = files.get_abs_path(base, filename)
            if files.exists(candidate):
                return candidate
    # Fall back to the canonical resolution. This keeps callers whose `get_paths`
    # is patched to return files (tests) or whose dir list is empty working, and
    # it is the only path taken when the scan cannot prove a file exists.
    try:
        found = subagents.get_paths(agent, "tools", tool_name + ".py")
    except Exception:
        return None
    for path in found:
        if files.exists(path):
            return path
    return None


def _schema_for_tool(agent: Any, tool_name: str, prompt: str) -> dict[str, Any]:
    if schema := _schema_from_embedded_json(prompt):
        return schema
    action_schema = _action_schema_from_prompt(tool_name, prompt)
    path = _resolve_tool_file(agent, tool_name)
    if path:
        relative = os.path.relpath(os.path.realpath(path), files.get_abs_path()).replace(os.sep, "/")
        properties = BUNDLED_TOOL_PARAMETERS.get(relative)
        if properties is not None:
            merged = deepcopy(properties)
            if action_schema is not None and "action" not in merged:
                merged["action"] = action_schema
            return {
                "type": "object",
                "properties": merged,
                "additionalProperties": True,
            }
        # A custom implementation shadows the bundled contract.
    if action_schema is not None:
        # The doc dispatches on `action` but declares no machine-readable schema.
        # Without the enum the model cannot know an argument exists, so every call
        # arrives action-less and the tool refuses it.
        return {
            "type": "object",
            "properties": {"action": action_schema},
            "additionalProperties": True,
            "required": ["action"],
        }
    return _schema_from_prompt(prompt)


def _action_schema_from_prompt(tool_name: str, prompt: str) -> dict[str, Any] | None:
    """The `action` enum a doc declares via `{"tool_name": "<tool>:<action>"}`.

    Plugin docs such as `todo_tool` dispatch on an action suffix and describe the
    argument tables only as prose, so the schema builder sees none of it. The
    examples are the machine-readable declaration; collect them so `action` is a
    real, enumerated property instead of a note the model never receives.
    """
    actions: list[str] = []
    for match in TOOL_NAME_ACTION_EXAMPLE_PATTERN.finditer(prompt or ""):
        name, action = match.group(1).strip(), match.group(2).strip()
        if name != tool_name or not action:
            continue
        if FUNCTION_NAME_PATTERN.fullmatch(action) and action not in actions:
            actions.append(action)
    # A section heading may be the only declaration for an action with no JSON
    # example (e.g. `unlink_chat`), and the implementation accepts it all the
    # same. Missing it would leave a real action unenumerated.
    heading_prefix = f"{tool_name}:"
    for match in TOOL_HEADING_PATTERN.finditer(prompt or ""):
        token = match.group(1).strip().split(None, 1)[0].strip("`'\" :")
        if not token.startswith(heading_prefix):
            continue
        action = token[len(heading_prefix) :].strip()
        if action and FUNCTION_NAME_PATTERN.fullmatch(action) and action not in actions:
            actions.append(action)
    if not actions:
        return None
    return {"type": "string", "enum": actions}


def _schema_from_embedded_json(prompt: str) -> dict[str, Any]:
    marker = "Input schema for tool_args:"
    index = (prompt or "").find(marker)
    if index == -1:
        return {}
    tail = prompt[index + len(marker) :].strip()
    candidate = _balanced_json_object(tail)
    if not candidate:
        return {}
    try:
        return _schema_from_any(json.loads(candidate))
    except Exception:
        return {}


def _schema_from_any(schema: Any) -> dict[str, Any]:
    if isinstance(schema, dict):
        normalized = dict(schema)
        normalized.setdefault("type", "object")
        if normalized.get("type") == "object" and not isinstance(
            normalized.get("properties"), dict
        ):
            normalized["properties"] = {}
        normalized.setdefault("additionalProperties", True)
        return normalized
    return _permissive_schema()


def _permissive_schema() -> dict[str, Any]:
    return {"type": "object", "properties": {}, "additionalProperties": True}


def _balanced_json_object(text: str) -> str:
    start = text.find("{")
    if start == -1:
        return ""
    depth = 0
    in_string = False
    escape = False
    for index, char in enumerate(text[start:], start=start):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return ""


def _compact_tools_enabled() -> bool:
    import os

    return os.environ.get("A0_COMPACT_TOOLS", "0") == "1"


def _compact_tools_exempt() -> set[str]:
    import os

    raw = os.environ.get(
        "A0_COMPACT_TOOLS_EXEMPT",
        "response,code_execution_tool,parallel,task,subagent",
    ) or ""
    return {part.strip() for part in raw.split(",") if part.strip()}


def _compact_tools_limit() -> int:
    import os

    try:
        return int(os.environ.get("A0_COMPACT_TOOLS_LIMIT", "600") or "600")
    except ValueError:
        return 600


def _dedupe_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for tool in tools:
        name = str(tool.get("name") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        result.append(tool)
    return result


def _compact_schema_description(text: str, limit: int) -> str:
    """Native tool descriptions duplicate the system tool docs; keep the head."""
    if limit <= 0 or len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    if cut < limit // 2:
        cut = limit
    return text[:cut].rstrip()


#: `_native_tool_description` is a pure function of (prompt, tool_name) that
#: re-parses every fenced JSON example in the doc. Measured 173 ms per build for
#: 68 docs, and the schema build runs on every turn where the file signature
#: changes — the docs themselves are static across turns. Bounded by count and
#: keyed on the doc text, so a prompt edit simply misses.
_NATIVE_DESC_CACHE: dict[tuple[str, str], str] = {}
_NATIVE_DESC_CACHE_LIMIT = 256


def _native_tool_description(prompt: str, tool_name: str) -> str:
    key = (tool_name, prompt)
    hit = _NATIVE_DESC_CACHE.get(key)
    if hit is not None:
        return hit
    value = _native_tool_description_uncached(prompt, tool_name)
    if len(_NATIVE_DESC_CACHE) >= _NATIVE_DESC_CACHE_LIMIT:
        _NATIVE_DESC_CACHE.clear()
    _NATIVE_DESC_CACHE[key] = value
    return value


def _native_tool_description_uncached(prompt: str, tool_name: str) -> str:
    def arguments_examples(text: str) -> str:
        for root in extract_tools.extract_json_root_strings(text):
            request = extract_tools.extract_tool_request(root)
            if request is None:
                continue
            name = request.get("tool_name") or request.get("tool")
            args = request.get("tool_args", request.get("args"))
            if not isinstance(name, str) or not isinstance(args, dict):
                continue
            label = "Arguments example" if name == tool_name else f"Call {name} with arguments"
            example = f"{label}:\n```json\n{json.dumps(args, ensure_ascii=False)}\n```"
            text = text.replace(root, example)
        return text

    parts = []
    end = 0
    for match in FENCED_EXAMPLE_PATTERN.finditer(prompt):
        parts.append(arguments_examples(prompt[end:match.start()]))
        body = match.group("body")
        projected = arguments_examples(body) if match.group("language").strip().lower() == "json" else body
        parts.append(projected + "\n" if projected != body else match.group(0))
        end = match.end()
    parts.append(arguments_examples(prompt[end:]))
    return "".join(parts).strip() or tool_name

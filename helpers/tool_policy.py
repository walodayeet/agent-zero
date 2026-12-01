from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import os
import re
import time
from typing import Any

from helpers import files, plugins, subagents
from helpers.errors import RepairableException
from helpers.tool_actions import (
    BUNDLED_ACTIONS, MEMORY_ACTIONS, MEMORY_TOOL_ID, ToolActions,
    action_policy_id, bundled_path, requested_actions,
)


PLUGIN_NAME = "_tool_access"
PROMPT_PREFIX = "agent.system.tool."
PROMPT_SUFFIX = ".md"
NON_CONFIGURABLE_TOOLS = frozenset({"response", "vision_load"})
LEGACY_TOOL_IDS = {
    f"plugin:_{name}:{name}": (f"local:{name}",)
    for name in ("a2a_chat", "notify_user", "scheduler", "search_engine", "wait")
}
LEGACY_TOOL_IDS["plugin:_behavior_adjustment:behavior_adjustment"] = (
    "plugin:_memory:behaviour_adjustment",
    "plugin:_behavior_adjustment:behaviour_adjustment",
)


@dataclass(frozen=True)
class ToolPolicyDecision:
    allowed: bool
    tool_id: str
    source: str
    mode: str
    reason: str = ""


def normalize_policy(config: Any) -> dict[str, Any]:
    raw = dict(config) if isinstance(config, dict) else {}
    mode = str(raw.get("mode") or "inherit").strip().lower()
    default = str(raw.get("default") or "allow").strip().lower()
    mcp_default = str(raw.get("mcp_default") or "allow").strip().lower()
    raw["mode"] = "custom" if mode == "custom" else "inherit"
    raw["default"] = "block" if default == "block" else "allow"
    raw["mcp_default"] = "block" if mcp_default == "block" else "allow"
    raw["allowed"] = _normalize_ids(raw.get("allowed"))
    raw["blocked"] = _normalize_ids(raw.get("blocked"))
    return raw


_POLICY_CACHE: dict[tuple[str, str], tuple[tuple, float, dict[str, Any]]] = {}
_POLICY_TTL_SECONDS = 2.0


def _fallback_policy_signature() -> tuple:
    """The default `_tool_access` config can be read when no custom policy exists."""
    plugin_dir = plugins.find_plugin_dir(PLUGIN_NAME)
    if not plugin_dir:
        return ("missing",)
    path = files.get_abs_path(plugin_dir, plugins.CONFIG_DEFAULT_FILE_NAME)
    try:
        stat = os.stat(path)
        return (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (str(path), -1, -1)


def _policy_asset_signature(assets: list[dict[str, Any]]) -> tuple:
    signature = []
    for asset in assets:
        path = str(asset.get("path") or "")
        try:
            stat = os.stat(path)
            signature.append((path, stat.st_mtime_ns, stat.st_size))
        except OSError:
            signature.append((path, -1, -1))
    return tuple(signature)


def _resolve_policy(assets: list[dict[str, Any]]) -> dict[str, Any]:
    for asset in assets:
        config = files.read_file_json(asset["path"])
        if not isinstance(config, dict) or not any(
            key in config
            for key in ("mode", "default", "mcp_default", "allowed", "blocked")
        ):
            continue
        policy = normalize_policy(config)
        if policy["mode"] == "custom":
            return policy
    return normalize_policy(plugins.get_default_plugin_config(PLUGIN_NAME))


def get_policy(agent: Any) -> dict[str, Any]:
    from helpers import projects

    project_name = projects.get_context_project_name(agent.context) or ""
    profile = str(getattr(agent.config, "profile", "") or "")
    assets = list(
        plugins.find_plugin_assets(
            plugins.CONFIG_FILE_NAME,
            plugin_name=PLUGIN_NAME,
            project_name=project_name,
            agent_profile=profile,
            only_first=False,
        )
    )

    # Callers (Telegram/WhatsApp settings UIs) mutate the returned dict, so the
    # cache stores the resolved policy and hands out copies.
    key = (project_name, profile)
    signature = (_policy_asset_signature(assets), _fallback_policy_signature())
    now = time.monotonic()
    cached = _POLICY_CACHE.get(key)
    if (
        cached is not None
        and cached[0] == signature
        and (now - cached[1]) < _POLICY_TTL_SECONDS
    ):
        return deepcopy(cached[2])

    policy = _resolve_policy(assets)
    _POLICY_CACHE[key] = (signature, now, policy)
    return deepcopy(policy)


def get_tool_catalog(agent: Any) -> list[dict[str, Any]]:
    tool_paths = _local_tool_paths(agent)
    descriptions = _tool_descriptions(agent, set(tool_paths))
    catalog: list[dict[str, Any]] = []
    seen: set[str] = set()
    action_ids: set[str] = set()
    for name, tool_path in tool_paths.items():
        if name in NON_CONFIGURABLE_TOOLS:
            continue
        tool_id, origin = _canonical_from_path(tool_path, name)
        if tool_id in seen:
            continue
        seen.add(tool_id)
        actions = _actions_for_path(tool_id, tool_path)
        if actions:
            action_ids.update(action_policy_id(tool_id, action) for action in actions.actions)
        catalog.append(
            {
                "id": tool_id,
                "name": name,
                "label": name.replace("_", " ").title(),
                "origin": origin,
                "description": descriptions.get(name, ""),
                "available": True,
                **({"actions": list(actions.actions)} if actions else {}),
            }
        )

    try:
        from helpers.mcp_handler import MCPConfig

        for item in MCPConfig.get_for_agent(agent).get_tools():
            qualified, tool = next(iter(item.items()))
            tool_id = canonical_mcp_id(qualified)
            if tool_id in seen:
                continue
            server_name, _, tool_name = qualified.partition(".")
            seen.add(tool_id)
            catalog.append(
                {
                    "id": tool_id,
                    "name": qualified,
                    "label": " · ".join(
                        part.replace("_", " ").strip().title()
                        for part in (
                            server_name,
                            str(tool.get("title") or tool.get("name") or tool_name),
                        )
                        if part
                    ),
                    "description": str(tool.get("description") or ""),
                    "origin": f"MCP · {str(tool.get('server') or '').strip()}",
                    "available": True,
                }
            )
    except Exception:
        pass

    legacy_entries = {
        legacy_id: item
        for item in catalog
        for legacy_id in LEGACY_TOOL_IDS.get(item["id"], ())
    }
    policy = get_policy(agent)
    for tool_id in [*policy["allowed"], *policy["blocked"]]:
        if (
            tool_id in seen or tool_id in action_ids
            or _tool_name_from_id(tool_id) in NON_CONFIGURABLE_TOOLS
        ):
            continue
        seen.add(tool_id)
        name = _tool_name_from_id(tool_id)
        if replacement := legacy_entries.get(tool_id):
            catalog.append({
                **replacement,
                "id": tool_id,
                "label": f'{replacement["label"]} (legacy permission)',
            })
            continue
        catalog.append(
            {
                "id": tool_id,
                "name": name,
                "label": name.replace("_", " ").title(),
                "description": "",
                "origin": "Unavailable",
                "available": False,
            }
        )

    catalog.sort(key=lambda item: (item["label"].casefold(), item["id"]))
    return catalog


def canonical_mcp_id(tool_name: str) -> str:
    server, separator, name = str(tool_name or "").partition(".")
    return f"mcp:{server}:{name}" if separator and server and name else ""


def _canonical_tool_id(agent: Any, tool_name: str) -> str:
    return _tool_identity(agent, tool_name)[0]


_IDENTITY_CACHE: dict[tuple, tuple[str, str]] = {}
_IDENTITY_CACHE_LIMIT = 4096


def _tool_dirs(agent: Any) -> tuple[str, ...]:
    """Tool search directories, resolved once per turn (1-2 ms).

    `get_paths(agent, "tools", "<name>.py")` re-resolves this directory list and
    stats a candidate file for *every* tool: a system-prompt build asks for ~150,
    which cost ~0.2 s per turn.
    """
    turn = getattr(agent, "_turn_started", None)
    cached = getattr(agent, "_a0_tool_dirs", None)
    if turn is not None and isinstance(cached, dict) and cached.get("turn") == turn:
        return cached["dirs"]
    try:
        dirs = tuple(subagents.get_paths(agent, "tools") or ())
    except Exception:
        dirs = ()
    if turn is not None:
        try:
            agent._a0_tool_dirs = {"turn": turn, "dirs": dirs}
        except Exception:
            pass
    return dirs


def _identity_scope(agent: Any) -> tuple | None:
    try:
        from helpers import projects

        project = projects.get_context_project_name(agent.context) or ""
    except Exception:
        project = ""
    profile = str(getattr(getattr(agent, "config", None), "profile", "") or "")
    dirs = _tool_dirs(agent)
    if not dirs:
        return None
    # `dirs` changes whenever a tool directory is added or removed (plugin
    # install, project/usr override), so it keys the cache far better than a
    # timestamp and never needs an explicit invalidation.
    return (profile, project, dirs)


def _cached_identity(agent: Any, tool_name: str) -> tuple[str, str] | None:
    scope = _identity_scope(agent)
    if scope is None:
        return None
    return _IDENTITY_CACHE.get((*scope, tool_name))


def _tool_identity(agent: Any, tool_name: str) -> tuple[str, str]:
    cached = _cached_identity(agent, tool_name)
    if cached is not None:
        return cached

    if mcp_id := canonical_mcp_id(tool_name):
        try:
            from helpers.mcp_handler import MCPConfig

            if MCPConfig.get_for_agent(agent).has_tool(tool_name):
                return (mcp_id, "")
        except Exception:
            pass

    path = ""
    dirs = _tool_dirs(agent)
    if not dirs:
        # Miniature/fake agents (tests, tools built without a context) may not
        # resolve a bare directory list; keep the original contract for them.
        dirs = tuple(subagents.get_paths(agent, "tools", f"{tool_name}.py") or ())
    for candidate in dirs:
        # Directory entries (`get_paths(agent, "tools")`) and, for callers that
        # resolve with the filename (tests, `must_exist_completely`), the file
        # itself.
        if candidate.endswith(f"{tool_name}.py"):
            if files.exists(candidate):
                path = candidate
                break
            continue
        full = files.get_abs_path(candidate, f"{tool_name}.py")
        if files.exists(full):
            path = full
            break
    result = (
        (_canonical_from_path(path, tool_name)[0] if path else f"local:{tool_name}"),
        path,
    )
    scope = _identity_scope(agent)
    if scope is not None:
        if len(_IDENTITY_CACHE) > _IDENTITY_CACHE_LIMIT:
            _IDENTITY_CACHE.clear()
        _IDENTITY_CACHE[(*scope, tool_name)] = result
    return result


_BUNDLED_REALPATHS: dict[str, str] = {}


def _bundled_realpath(tool_id: str) -> str:
    cached = _BUNDLED_REALPATHS.get(tool_id)
    if cached is None:
        cached = os.path.realpath(files.get_abs_path(bundled_path(tool_id)))
        _BUNDLED_REALPATHS[tool_id] = cached
    return cached


def _actions_for_path(tool_id: str, path: str) -> ToolActions | None:
    spec = BUNDLED_ACTIONS.get(tool_id)
    if spec and path and os.path.realpath(path) == _bundled_realpath(tool_id):
        return spec
    return None


def get_tool_actions(agent: Any, tool_name: str) -> ToolActions | None:
    tool_id, path = _tool_identity(agent, tool_name)
    return _actions_for_path(tool_id, path)


def _decision_memo(agent: Any) -> dict | None:
    """Per-turn memo of policy decisions (identity + policy resolution per tool).

    A system-prompt build resolves the same ~150 tools and again for the tool
    schema on every model call; each miss deep-copies the policy dict.
    """
    token = getattr(agent, "_turn_started", None)
    if token is None:
        return None
    try:
        from helpers import projects

        project = projects.get_context_project_name(agent.context) or ""
    except Exception:
        project = ""
    profile = str(getattr(getattr(agent, "config", None), "profile", "") or "")
    key = (token, profile, project)
    memo = getattr(agent, "_a0_tool_decision_memo", None)
    if not isinstance(memo, dict) or memo.get("key") != key:
        memo = {"key": key, "entries": {}, "policies": {}}
        try:
            agent._a0_tool_decision_memo = memo
        except Exception:
            return None
    return memo


def resolve_tool(
    agent: Any,
    tool_name: str,
    *,
    canonical_id: str = "",
    action: str | None = None,
    tool_args: dict[str, Any] | None = None,
    _policy: dict[str, Any] | None = None,
) -> ToolPolicyDecision:
    memo = _decision_memo(agent)
    if memo is None or tool_args is not None:
        return _resolve_tool_uncached(
            agent,
            tool_name,
            canonical_id=canonical_id,
            action=action,
            tool_args=tool_args,
            _policy=_policy,
        )
    if _policy is not None:
        policy = _policy
    else:
        # One copy per turn: `get_policy` deep-copies the resolved policy on
        # every call, and the prompt path asks for it a few hundred times.
        policy = memo.get("agent_policy")
        if policy is None:
            policy = get_policy(agent)
            memo["agent_policy"] = policy
    policies = memo["policies"]
    policies.setdefault(id(policy), policy)  # keep the object alive so ids stay unique
    key = (tool_name, canonical_id, action, id(policy))
    cached = memo["entries"].get(key)
    if cached is not None:
        return cached
    decision = _resolve_tool_uncached(
        agent,
        tool_name,
        canonical_id=canonical_id,
        action=action,
        tool_args=None,
        _policy=policy,
    )
    memo["entries"][key] = decision
    return decision


def _resolve_tool_uncached(
    agent: Any,
    tool_name: str,
    *,
    canonical_id: str = "",
    action: str | None = None,
    tool_args: dict[str, Any] | None = None,
    _policy: dict[str, Any] | None = None,
) -> ToolPolicyDecision:
    if canonical_id:
        tool_id = canonical_id
        spec = BUNDLED_ACTIONS.get(tool_id)
    else:
        tool_id, path = _tool_identity(agent, tool_name)
        spec = _actions_for_path(tool_id, path)
    requested = str(tool_name or "").strip()
    name = _tool_name_from_id(tool_id) if requested == tool_id else requested
    if name in NON_CONFIGURABLE_TOOLS:
        source = "framework-required" if name == "response" else "runtime-config"
        return ToolPolicyDecision(True, tool_id, source, "invariant")

    policy = _policy if _policy is not None else get_policy(agent)
    if policy["mode"] != "custom":
        return ToolPolicyDecision(True, tool_id, "inherited", "inherit")

    if tool_id == "plugin:_a0_connector:input_remote":
        execution = resolve_tool(
            agent, "code_execution_remote",
            canonical_id="plugin:_a0_connector:code_execution_remote",
            action="terminal", _policy=policy,
        )
        if not execution.allowed:
            return ToolPolicyDecision(
                False, tool_id, execution.source, execution.mode, "requires code_execution_remote:terminal"
            )

    policy_ids = {tool_id, *LEGACY_TOOL_IDS.get(tool_id, ())}
    if tool_id == "plugin:_behavior_adjustment:behaviour_adjustment":
        policy_ids.update(LEGACY_TOOL_IDS["plugin:_behavior_adjustment:behavior_adjustment"])
        policy_ids.add("plugin:_behavior_adjustment:behavior_adjustment")
    if spec:
        discovery = tool_args is None and action is None
        actions = list(spec.actions) if discovery else requested_actions(
            tool_id, tool_args if tool_args is not None else {spec.argument: action}
        )
        decisions = [
            _resolve_policy_ids(policy, tool_id, policy_ids | {action_policy_id(tool_id, value)})
            for value in actions
        ]
        if discovery:
            return next((decision for decision in decisions if decision.allowed), decisions[0])
        return next((decision for decision in decisions if not decision.allowed), decisions[0])
    if tool_id in {action_policy_id(MEMORY_TOOL_ID, value) for value in MEMORY_ACTIONS}:
        policy_ids.add(MEMORY_TOOL_ID)

    return _resolve_policy_ids(policy, tool_id, policy_ids)


def _resolve_policy_ids(policy: dict[str, Any], tool_id: str, policy_ids: set[str]) -> ToolPolicyDecision:

    if policy_ids.intersection(policy["blocked"]):
        return ToolPolicyDecision(
            False, tool_id, "scoped-policy", "custom", "blocked explicitly"
        )
    if policy_ids.intersection(policy["allowed"]):
        return ToolPolicyDecision(True, tool_id, "scoped-policy", "custom")

    default_key = "mcp_default" if tool_id.startswith("mcp:") else "default"
    is_allowed = policy[default_key] == "allow"
    return ToolPolicyDecision(
        is_allowed,
        tool_id,
        "scoped-default",
        "custom",
        "blocked by default" if not is_allowed else "",
    )


def ensure_tool_allowed(
    agent: Any,
    tool_name: str,
    *,
    canonical_id: str = "",
    action: str | None = None,
    tool_args: dict[str, Any] | None = None,
) -> ToolPolicyDecision:
    decision = resolve_tool(agent, tool_name, canonical_id=canonical_id, action=action, tool_args=tool_args)
    if decision.allowed:
        return decision
    profile = str(getattr(getattr(agent, "config", None), "profile", "") or "default")
    raise RepairableException(
        f'Tool "{tool_name}" is blocked for agent profile "{profile}".'
    )


def allowed_memory_actions(
    agent: Any, *, _policy: dict[str, Any] | None = None
) -> list[str] | None:
    return allowed_tool_actions(agent, "memory", _policy=_policy)


def allowed_tool_actions(
    agent: Any, tool_name: str, *, _policy: dict[str, Any] | None = None,
) -> list[str] | None:
    tool_id, path = _tool_identity(agent, tool_name)
    spec = _actions_for_path(tool_id, path)
    if not spec:
        return None
    policy = _policy if _policy is not None else get_policy(agent)
    return [
        action
        for action in spec.actions
        if resolve_tool(
            agent, tool_name, canonical_id=tool_id, action=action, _policy=policy
        ).allowed
    ]


def filter_tool_prompt(agent: Any, prompt_file: str, prompt: str) -> str:
    return filter_tool_prompts(agent, [(prompt_file, prompt)])[0]


def filter_tool_prompts(
    agent: Any, prompts: list[tuple[str, str]],
    *, _policy: dict[str, Any] | None = None,
) -> list[str]:
    policy = _policy if _policy is not None else get_policy(agent)
    if policy["mode"] != "custom":
        return [prompt for _prompt_file, prompt in prompts]

    known_names = _policy_tool_names(agent, policy)
    names_by_prompt = {
        prompt_file: _prompt_tool_names(prompt_file, prompt, known_names)
        for prompt_file, prompt in prompts
    }
    prompt_names = {name for names in names_by_prompt.values() for name in names}
    allowed_names = {
        name
        for name in known_names | prompt_names
        if resolve_tool(agent, name, _policy=policy).allowed
    }
    filtered = [
        _filter_tool_prompt(
            prompt_file, prompt, known_names, allowed_names,
            names=names_by_prompt.get(prompt_file),
        )
        for prompt_file, prompt in prompts
    ]
    for name in sorted(prompt_names & allowed_names):
        spec = get_tool_actions(agent, name)
        actions = allowed_tool_actions(agent, name, _policy=policy) if spec else None
        if spec and actions is not None and len(actions) < len(spec.actions):
            for index, (prompt_file, _prompt) in enumerate(prompts):
                if filtered[index] and name in names_by_prompt.get(prompt_file, ()):
                    filtered[index] += (
                        f"\nPermitted {name} actions for this agent: "
                        + ", ".join(actions)
                        + f". All other {name} actions are blocked.\n"
                    )
    return filtered


def _filter_tool_prompt(
    prompt_file: str,
    prompt: str,
    known_names: set[str],
    allowed_names: set[str],
    *,
    names: list[str] | None = None,
) -> str:
    if names is None:
        names = _prompt_tool_names(prompt_file, prompt, known_names)
    if names and not any(name in allowed_names for name in names):
        return ""

    blocked_names = known_names - allowed_names
    if not blocked_names:
        return prompt
    patterns = [
        re.compile(
            rf"(?:`{re.escape(name)}`|[\"']{re.escape(name)}[\"']|"
            rf"(?<![A-Za-z0-9_-]){re.escape(name)}\s+tool\b)",
            re.IGNORECASE,
        )
        for name in sorted(blocked_names, key=len, reverse=True)
    ]
    prompt = re.sub(
        r"^[ \t]*(?P<fence>`{3,}|~{3,})[ \t]*json\b[^\r\n]*\r?\n"
        r".*?^[ \t]*(?P=fence)[ \t]*(?:\r?\n|$)",
        lambda match: (
            ""
            if any(pattern.search(match.group(0)) for pattern in patterns)
            else match.group(0)
        ),
        prompt,
        flags=re.IGNORECASE | re.MULTILINE | re.DOTALL,
    )
    return "".join(
        line
        for line in prompt.splitlines(keepends=True)
        if not any(pattern.search(line) for pattern in patterns)
    )


def _local_tool_paths(agent: Any) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in files.get_unique_filenames_in_dirs(
        subagents.get_paths(agent, "tools"), "*.py"
    ):
        name = os.path.splitext(os.path.basename(path))[0]
        if name not in {"__init__", "unknown"}:
            result[name] = path
    return result


def _policy_tool_names(agent: Any, policy: dict[str, Any]) -> set[str]:
    names = set(_local_tool_paths(agent))
    names.update(
        _tool_name_from_id(tool_id)
        for tool_id in [*policy["allowed"], *policy["blocked"]]
        if not tool_id.startswith("mcp:")
    )
    return names


#: Every heading/bullet token a tool prompt can use to declare a tool name.
#: Scanning once per prompt and intersecting with `known_names` replaced ~10k
#: per-name regex searches per system-prompt build (`_prompt_declares_tool` was
#: 1.3 s of the 1.6 s build measured after a warm start).
_DECLARED_HEADING_RE = re.compile(
    r"^\s{0,3}#{1,6}\s+`?([A-Za-z0-9_.:-]+)`?(?:\s|:|$)", re.IGNORECASE | re.MULTILINE
)
_DECLARED_BULLET_RE = re.compile(
    r"^\s*-\s+`([A-Za-z0-9_.:-]+)`\s*:", re.IGNORECASE | re.MULTILINE
)


def _declared_names(prompt: str) -> set[str]:
    text = prompt or ""
    return {
        match.group(1)
        for match in _DECLARED_HEADING_RE.finditer(text)
    } | {
        match.group(1)
        for match in _DECLARED_BULLET_RE.finditer(text)
    }


def _prompt_tool_names(
    prompt_file: str, prompt: str, known_names: set[str]
) -> list[str]:
    fallback = _prompt_name(prompt_file)
    declared_tokens = _declared_names(prompt)
    declared = sorted(
        name for name in known_names if name in declared_tokens
    )
    if fallback in known_names:
        return list(dict.fromkeys([fallback, *declared]))
    return declared or ([fallback] if fallback else [])


def _prompt_declares_tool(prompt: str, name: str) -> bool:
    return name in _declared_names(prompt)


def _prompt_name(prompt_file: str) -> str:
    basename = os.path.basename(prompt_file)
    if basename.startswith(PROMPT_PREFIX) and basename.endswith(PROMPT_SUFFIX):
        return basename[len(PROMPT_PREFIX) : -len(PROMPT_SUFFIX)]
    return ""


def _tool_descriptions(agent: Any, tool_names: set[str]) -> dict[str, str]:
    descriptions: dict[str, str] = {}
    prompt_files = files.get_unique_filenames_in_dirs(
        subagents.get_paths(agent, "prompts"), f"{PROMPT_PREFIX}*{PROMPT_SUFFIX}"
    )
    for prompt_file in prompt_files:
        try:
            prompt = agent.read_prompt(os.path.basename(prompt_file))
        except Exception:
            continue
        for name in _prompt_tool_names(prompt_file, prompt, tool_names):
            if name in tool_names and name not in descriptions:
                descriptions[name] = tool_prompt_description(prompt, name)[:512]
    return descriptions


def _canonical_from_path(path: str, name: str) -> tuple[str, str]:
    if plugin_id := plugins.get_plugin_name_from_path(path):
        return f"plugin:{plugin_id}:{name}", f"Plugin · {plugin_id}"
    return f"local:{name}", "Agent Zero"


def _normalize_ids(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for value in raw:
        tool_id = str(value or "").strip()
        if tool_id and tool_id not in result:
            result.append(tool_id)
    return result


def tool_prompt_description(
    prompt: str,
    name: str,
    *,
    fallback: str = "",
) -> str:
    declaration = re.search(
        rf"^\s*-\s+`{re.escape(name)}`:\s+(.+)$",
        prompt or "",
        re.IGNORECASE | re.MULTILINE,
    )
    if declaration:
        return declaration.group(1).strip()
    in_fence = False
    for raw_line in (prompt or "").splitlines():
        line = raw_line.strip()
        if line.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence or not line or line.startswith("#"):
            continue
        return line
    return fallback or name.replace("_", " ").strip().capitalize()


def _tool_name_from_id(tool_id: str) -> str:
    parts = str(tool_id or "").split(":")
    return parts[min(2 if parts[0] in {"plugin", "mcp"} else 1, len(parts) - 1)]

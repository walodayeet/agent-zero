"""Per-agent system-prompt cache keyed by the sources it actually reads.

The system prompt is expensive to rebuild (prompt files, tool manuals, skills
index, plugin configs, project prompt-include files) and is rebuilt on every user
message today. This module fingerprints only the *inputs* of that build, so an
agent keeps its rendered prompt across turns while any real change (prompt edit,
plugin config toggle, behavior rules, project prompt-include, secrets, model
switch, channel handler on the context) invalidates it.

Cache scope is **one agent** (one chat). It is deliberately not shared between
chats: several hooks are context-dependent (email/Telegram/WhatsApp handlers,
project prompt-include, behavior rules).
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from typing import Any

_LOCK = threading.Lock()
_EPOCH = 0


def bump_epoch() -> None:
    """Invalidate every fingerprint (plugin/config changes call this)."""
    global _EPOCH
    with _LOCK:
        _EPOCH += 1


def _stats(paths: list[str]) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    for path in paths:
        try:
            st = os.stat(path)
            out.append((path, st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((path, 0, 0))
    return out


def _walk_files(root: str, suffix: str, *, max_depth: int = 4, limit: int = 200) -> list[str]:
    found: list[str] = []
    if not root or not os.path.isdir(root):
        return found
    base_depth = root.rstrip(os.sep).count(os.sep)
    for directory, dirnames, filenames in os.walk(root):
        depth = directory.rstrip(os.sep).count(os.sep) - base_depth
        if depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = [name for name in dirnames if name not in {".git", "node_modules", "__pycache__", ".venv"}]
        for name in filenames:
            if name.endswith(suffix):
                found.append(os.path.join(directory, name))
                if len(found) >= limit:
                    return found
    return found


def _md_files(dirs: list[str]) -> list[str]:
    found: list[str] = []
    for directory in dirs:
        try:
            for root, dirnames, filenames in os.walk(directory):
                dirnames[:] = [name for name in dirnames if name not in {"__pycache__", ".git"}]
                found.extend(os.path.join(root, name) for name in filenames if name.endswith(".md"))
        except OSError:
            continue
    return found


#: Directory listings cached until a traversed directory's mtime moves. Only the
#: WALK/LISTDIR result is cached -- callers still stat every file, because a
#: directory mtime does not change when an existing file's content is edited.
_FILE_LIST_CACHE: dict[tuple, tuple[tuple[tuple[str, int], ...], tuple[str, ...]]] = {}
_FILE_LIST_CACHE_LIMIT = 12


def _dir_mtime_ns(path: str) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return -1


def _cached_listing(key: tuple, build) -> list[str]:
    """Reuse a walk/listdir result while every traversed directory is unchanged.

    A directory's mtime moves on entry add/remove/rename, so a new nested file or
    subdirectory invalidates the listing; editing an existing file does not, which
    is why per-file `_stats` must stay outside this cache. Any directory that could
    gain a file we did not see is recorded in the signature (see the builders).
    """
    cached = _FILE_LIST_CACHE.get(key)
    if cached is not None:
        signature, files = cached
        if all(_dir_mtime_ns(path) == mtime for path, mtime in signature):
            return list(files)
    files, signature = build()
    if len(_FILE_LIST_CACHE) >= _FILE_LIST_CACHE_LIMIT:
        _FILE_LIST_CACHE.clear()
    _FILE_LIST_CACHE[key] = (signature, tuple(files))
    return files


def _skill_manifest_files(roots: list[str]) -> list[str]:
    def build():
        found: list[str] = []
        signature: list[tuple[str, int]] = []
        for root in roots:
            signature.append((root, _dir_mtime_ns(root)))
            try:
                names = os.listdir(root)
            except OSError:
                continue
            for name in names:
                base = os.path.join(root, name)
                if os.path.isfile(os.path.join(base, "SKILL.md")):
                    found.append(os.path.join(base, "SKILL.md"))
                elif os.path.isdir(base):
                    # No manifest yet. A SKILL.md created here later does not move the
                    # root's mtime, so watch the candidate directory itself. A manifest
                    # that already existed is covered by its own `_stats` entry (a
                    # deletion there yields `(path, 0, 0)`).
                    signature.append((base, _dir_mtime_ns(base)))
        return found, tuple(signature)

    return _cached_listing(("skills", tuple(roots)), build)


def _plugin_config_files(roots: list[str]) -> list[str]:
    def build():
        found: list[str] = []
        signature: list[tuple[str, int]] = []
        for root in roots:
            signature.append((root, _dir_mtime_ns(root)))
            try:
                names = os.listdir(root)
            except OSError:
                continue
            for name in names:
                base = os.path.join(root, name)
                # A plugin dir may gain any of the three manifests later, so watch
                # every directory, not just the roots.
                signature.append((base, _dir_mtime_ns(base)))
                for candidate in ("plugin.yaml", "config.json", "default_config.yaml"):
                    path = os.path.join(base, candidate)
                    if os.path.isfile(path):
                        found.append(path)
        return found, tuple(signature)

    return _cached_listing(("plugins", tuple(roots)), build)

#: Context keys that the system prompt actually reads. Everything else in
#: ``context.data`` is runtime bookkeeping (timestamps, queues, journal flags) and
#: must not invalidate the cached prompt every turn.
_CONTEXT_PROMPT_KEY_MARKERS = (
    "email",
    "telegram",
    "whatsapp",
    "handler",
    "channel",
    "bot",
    "chat_id",
)
#: `loaded_skills` is deliberately absent: skills are injected by
#: `IncludeLoadedSkills` in `message_loop_prompts_after`, not into the system
#: prompt. Keeping it here made every skill load mid-turn flip the fingerprint,
#: drop the cached system prompt and rebuild it (measured 5.4 s on one iteration).
_CONTEXT_PROMPT_KEYS = {"project", "chat_model_override"}


def _context_digest(agent: Any) -> Any:
    context = getattr(agent, "context", None)
    data = getattr(context, "data", None) or {}
    try:
        items = []
        for key in sorted(data):
            name = str(key).lower()
            if name not in _CONTEXT_PROMPT_KEYS and not any(
                marker in name for marker in _CONTEXT_PROMPT_KEY_MARKERS
            ):
                continue
            value = data[key]
            if isinstance(value, (str, int, float, bool)) or value is None:
                items.append((key, str(value)[:80]))
            else:
                items.append((key, type(value).__name__))
        return items
    except Exception:
        return ""


def _model_info(agent: Any) -> Any:
    try:
        from plugins._model_config.helpers.model_config import (
            get_chat_model_config,
            get_vision_model_config,
        )

        cfg = get_chat_model_config(agent) or {}
        return (cfg.get("provider"), cfg.get("model") or cfg.get("name"), bool(get_vision_model_config(agent) or cfg.get("vision")))
    except Exception:
        return ""


def _workdir_roots(agent: Any) -> list[str]:
    roots: list[str] = []
    try:
        from helpers import files, projects

        project = projects.get_context_project_name(getattr(agent, "context", None))
        if project:
            try:
                roots.append(files.get_abs_path(projects.get_project_folder(project)))
            except Exception:
                pass
        from helpers.settings import get_settings_for_prompt

        configured = (get_settings_for_prompt() or {}).get("workdir_path") or ""
        if configured:
            roots.append(files.get_abs_path_development(configured))
    except Exception:
        pass
    return roots


_SKILL_ROOTS_CACHE: dict[tuple[int, int], list[str]] = {}


def _skill_roots_for_fingerprint() -> list[str]:
    """`skills.get_skill_roots(None)` globs nine patterns (~370 ms warm).

    Memoised on the epoch so `bump_epoch()` (plugin/config changes) still forces
    a re-enumeration; skill *content* changes are still caught because
    `_stats()` below stats every manifest on every call.
    """
    from helpers import skills

    key = (_EPOCH, id(skills))
    hit = _SKILL_ROOTS_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        roots = list(skills.get_skill_roots(None) or [])
    except Exception:
        roots = []
    if len(_SKILL_ROOTS_CACHE) > 4:
        _SKILL_ROOTS_CACHE.clear()
    _SKILL_ROOTS_CACHE[key] = roots
    return roots


def fingerprint(agent: Any) -> str:
    return _fingerprint_uncached(agent)


def _fingerprint_uncached(agent: Any) -> str:
    from helpers import files, plugins, skills, subagents

    try:
        prompt_dirs = list(subagents.get_paths(agent, "prompts") or [])
    except Exception:
        prompt_dirs = [files.get_abs_path("prompts")]
    prompt_files = _md_files(prompt_dirs)

    skill_files: list[str] = []
    try:
        for root in _skill_roots_for_fingerprint():
            try:
                for name in os.listdir(root):
                    manifest = os.path.join(root, name, "SKILL.md")
                    if os.path.isfile(manifest):
                        skill_files.append(manifest)
            except OSError:
                continue
    except Exception:
        pass

    plugin_files: list[str] = []
    try:
        for root in plugins.get_plugin_roots() or []:
            try:
                for name in os.listdir(root):
                    base = os.path.join(root, name)
                    for candidate in ("plugin.yaml", "config.json", "default_config.yaml"):
                        path = os.path.join(base, candidate)
                        if os.path.isfile(path):
                            plugin_files.append(path)
            except OSError:
                continue
    except Exception:
        pass

    behavior_file = ""
    try:
        from plugins._behavior_adjustment.extensions.python.system_prompt._20_behavior_prompt import (
            get_custom_rules_file,
        )

        behavior_file = get_custom_rules_file(agent)
    except Exception:
        behavior_file = ""

    promptinclude_files: list[str] = []
    for root in _workdir_roots(agent):
        promptinclude_files.extend(_walk_files(root, ".promptinclude.md"))

    payload = {
        "epoch": _EPOCH,
        "profile": str(getattr(getattr(agent, "config", None), "profile", "") or ""),
        "knowledge": list(getattr(getattr(agent, "config", None), "knowledge_subdirs", ()) or ()),
        "project": repr(_context_digest(agent)),
        "model": _model_info(agent),
        "prompts": _stats(prompt_files),
        "skills": _stats(skill_files),
        "plugins": _stats(plugin_files),
        "behavior": _stats([behavior_file] if behavior_file else []),
        "promptinclude": _stats(promptinclude_files),
        "settings": _stats([files.get_abs_path("usr", "settings.json"), files.get_abs_path("usr", "secrets.env")]),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8", "replace")
    ).hexdigest()


# --- Optional cross-turn system-prompt reuse --------------------------------
#
# The rendered system prompt is byte-identical between consecutive turns (measured:
# two builds around an appended user message produced identical output across all 7
# sections), and rebuilding it costs ~110 ms. Reuse is OPT-IN because the inputs are
# not fully enumerable from inside this repo: a `usr/` extension that reads something
# not listed in `system_prompt_reuse_signature` can go stale while it is enabled.
#
# Safety, in order of importance:
#   * default OFF (`A0_PROMPT_REUSE=1` to enable);
#   * fail closed -- reuse only when EVERY loaded `system_prompt` extension class is in
#     `KNOWN_SYSTEM_PROMPT_EXTENSIONS`, so a newly installed plugin disables reuse
#     automatically instead of being served a stale section;
#   * `A0_PROMPT_REUSE_VERIFY=1` rebuilds and compares anyway, logs a mismatch and uses
#     the fresh build -- so the residual risk is observable before it is trusted.

import os as _os

REUSE_STORE_KEY = "_system_prompt_reuse"
REUSE_ENV = "A0_PROMPT_REUSE"
REUSE_VERIFY_ENV = "A0_PROMPT_REUSE_VERIFY"

KNOWN_SYSTEM_PROMPT_EXTENSIONS = frozenset(
    {
        "_09_text_editor_config.TextEditorConfig",
        "_10_main_prompt.MainPrompt",
        "_11_tools_prompt.ToolsPrompt",
        "_12_mcp_prompt.MCPToolsPrompt",
        "_13_secrets_prompt.SecretsPrompt",
        "_13_skills_prompt.SkillsPrompt",
        "_14_project_prompt.ProjectPrompt",
        "_16_promptinclude.PromptInclude",
        "_20_behavior_prompt.BehaviorPrompt",
        "_20_email_context.EmailContextPrompt",
        "_20_telegram_context.TelegramContextPrompt",
        "_20_wa_context.WhatsAppContextPrompt",
        "_45_device_workflow.DeviceWorkflow",
    }
)


def reuse_enabled() -> bool:
    return str(_os.environ.get(REUSE_ENV, "0")).strip().lower() in {"1", "true", "yes", "on"}


REUSE_VERIFY_EVERY_ENV = "A0_PROMPT_REUSE_VERIFY_EVERY"
REUSE_VERIFY_COUNTER_KEY = "_reuse_verify_n"


def reuse_verify_enabled() -> bool:
    return str(_os.environ.get(REUSE_VERIFY_ENV, "0")).strip().lower() in {"1", "true", "yes", "on"}


def reuse_verify_every() -> int:
    """Verify one reuse hit out of every N turns (0/1 = every turn).

    Rebuilding the prompt to compare it costs about the same as the build, so
    verifying on every turn makes reuse a net loss. Sampling keeps the safety
    net (a drift on any input still trips within N turns) while paying the
    rebuild cost once every N.
    """
    raw = _os.environ.get(REUSE_VERIFY_EVERY_ENV)
    if raw is None or not str(raw).strip():
        return 1
    try:
        return max(0, int(float(str(raw).strip())))
    except ValueError:
        return 1


def should_verify_this_turn(agent) -> bool:
    """True when this reuse hit should be rebuilt for comparison."""
    if not reuse_verify_enabled():
        return False
    every = reuse_verify_every()
    if every <= 1:
        return True
    store = getattr(agent, "data", None)
    if not isinstance(store, dict):
        return True
    n = int(store.get(REUSE_VERIFY_COUNTER_KEY, 0)) + 1
    store[REUSE_VERIFY_COUNTER_KEY] = n
    # First hit is always verified (early signal), then one in every `every`.
    return (n - 1) % every == 0


def _extension_set(agent):
    from helpers import extension as _ext

    try:
        classes = _ext._get_extension_classes("system_prompt", agent)
    except Exception:
        return None
    names = set()
    for cls in classes:
        module = str(getattr(cls, "__module__", "")).rsplit(".", 1)[-1]
        names.add(f"{module}.{cls.__name__}")
    return frozenset(names)


def _integration_context_keys() -> tuple[str, ...]:
    """The exact `context.data` keys the integration `system_prompt` extensions read.

    Imported from the plugins rather than hardcoded: an invented key silently returns
    None for ever, so enabling an integration mid-session would never invalidate the
    signature -- the one input this cache exists to track.
    """
    keys: list[str] = []
    try:
        from plugins._email_integration.helpers.dispatcher import CTX_EMAIL_HANDLER

        keys.append(CTX_EMAIL_HANDLER)
    except Exception:
        pass
    try:
        from plugins._telegram_integration.helpers.constants import CTX_TG_BOT, CTX_TG_BOT_CFG

        keys.extend((CTX_TG_BOT, CTX_TG_BOT_CFG))
    except Exception:
        pass
    try:
        from plugins._whatsapp_integration.helpers.handler import CTX_WA_CHAT_ID

        keys.append(CTX_WA_CHAT_ID)
    except Exception:
        pass
    return tuple(keys)


def _reuse_file_lists(agent):
    """Every file the known extensions render, with no hashing (stats are cheap)."""
    from helpers import files, plugins, subagents

    prompt_dirs = list(subagents.get_paths(agent, "prompts") or [])
    prompt_files = _md_files(prompt_dirs)

    skill_files = _skill_manifest_files(_skill_roots_for_fingerprint())

    plugin_files = _plugin_config_files(list(plugins.get_plugin_roots() or []))

    behavior_file = ""
    try:
        from plugins._behavior_adjustment.extensions.python.system_prompt._20_behavior_prompt import (
            get_custom_rules_file,
        )

        behavior_file = get_custom_rules_file(agent) or ""
    except Exception:
        behavior_file = ""

    # Mirror the extension's own lookup, including its cache: the signature must track
    # what `_16_promptinclude` actually renders, so a nested include it will not see
    # yet must not invalidate the reuse either. Falls back to a plain walk if the
    # plugin is unavailable.
    promptinclude_files: list[str] = []
    try:
        from plugins._promptinclude.extensions.python.system_prompt._16_promptinclude import (
            _resolve_workdir,
        )
        from plugins._promptinclude.helpers.scanner import (
            _build_ignore_spec,
            _cached_matching_files,
        )

        scan_path = _resolve_workdir(agent)
        cfg = plugins.get_plugin_config("_promptinclude", agent=agent) or {}
        if scan_path:
            # Pass the SAME ignore spec the extension builds: `_MATCH_CACHE` is keyed
            # without it, so a None spec here could populate the extension's cache with
            # gitignored files and change what the prompt renders.
            gitignore = str(cfg.get("gitignore", ""))
            promptinclude_files = _cached_matching_files(
                scan_path,
                cfg.get("name_pattern", "*.promptinclude.md"),
                int(cfg.get("max_depth", 10)),
                _build_ignore_spec(gitignore),
                gitignore,
            )
    except Exception:
        promptinclude_files = []
        for root in _workdir_roots(agent):
            promptinclude_files.extend(_walk_files(root, ".promptinclude.md"))

    return prompt_files, skill_files, plugin_files, behavior_file, promptinclude_files


PROTOCOL_PERSISTENT_KEYS = ("agents_md_instructions", "project_instructions")


def _project_prompt_files(agent) -> list[str]:
    """Files `_14_project_prompt` renders: project meta, instructions, AGENTS.md chain.

    Users edit these mid-session, and they feed both the prompt text and the
    `protocol_persistent` block that `agent.py` sends as the protocol message.
    """
    from helpers import files, projects

    context = getattr(agent, "context", None)
    try:
        name = projects.get_context_project_name(context) if context else None
    except Exception:
        return []
    if not name:
        return []
    try:
        meta = projects.get_project_meta(name)
        project_folder = projects.get_project_folder(name)
    except Exception:
        return []

    paths = [os.path.join(meta, f) for f in ("project.json", "secrets.env", "mcp_servers.json")]
    instructions = os.path.join(meta, "instructions")
    # The DIRECTORY is statted too: a newly added instruction file changes its mtime,
    # and a list built only from existing files would never see it.
    paths.append(instructions)
    try:
        for filename in sorted(os.listdir(instructions)):
            path = os.path.join(instructions, filename)
            if os.path.isfile(path):
                paths.append(path)
    except OSError:
        pass

    try:
        root_real = os.path.realpath(files.fix_dev_path(files.get_abs_path("")))
        target_real = os.path.realpath(files.fix_dev_path(project_folder))
        dirs = []
        cursor = target_real
        while True:
            dirs.append(cursor)
            if cursor == root_real:
                break
            parent = os.path.dirname(cursor)
            if parent == cursor:
                break
            cursor = parent
        for directory in dirs:
            # Every candidate name is statted even when absent: `get_agents_md_chain`
            # only returns files that exist, so a newly created AGENTS.md mid-chain
            # would otherwise leave the signature unchanged. `_stats` reports a missing
            # path as (path, 0, 0), so creation changes the signature.
            for filename in projects.PROJECT_AGENTS_MD_FILES:
                paths.append(os.path.join(directory, filename))
    except Exception:
        pass
    return paths


_REUSE_REFUSAL_LOGGED = False


def _log_reuse_refusal(exc: BaseException) -> None:
    """Say WHY reuse refused, once per process.

    A silent refusal looks exactly like a perf regression (the build goes back to
    ~130 ms with no error), so this is the diagnostic for the next person.
    """
    global _REUSE_REFUSAL_LOGGED
    if _REUSE_REFUSAL_LOGGED:
        return
    _REUSE_REFUSAL_LOGGED = True
    try:
        from helpers.print_style import PrintStyle

        PrintStyle.warning(
            "system-prompt reuse disabled: the signature could not be computed "
            f"({type(exc).__name__}: {exc})"
        )
    except Exception:
        pass


def system_prompt_reuse_signature(agent):
    """Identity of everything the KNOWN extensions read, or None to refuse reuse.

    Returns None when reuse is off, an unknown extension class is loaded, or a required
    input cannot be inspected (fail closed). File inputs are compared by
    `(path, mtime_ns, size)` rather than hashed: a directory mtime does NOT change when
    an existing file's content is edited, so only per-file stats catch a live prompt
    edit. The promptinclude list comes from the plugin's own cached matcher (root mtime
    + 60 s TTL -- the same view the build has), not from a plain walk.

    Cost is ~24 ms (file walks and stats, the tool policy, cached MCP names, and the
    secret/settings stats); the reuse it enables saves ~60-74 ms per turn.
    """
    if not reuse_enabled():
        return None
    classes = _extension_set(agent)
    if classes is None or not classes:
        return None
    if not classes <= KNOWN_SYSTEM_PROMPT_EXTENSIONS:
        return None

    try:
        prompt_files, skill_files, plugin_files, behavior_file, promptinclude_files = (
            _reuse_file_lists(agent)
        )
        prompt_stats = tuple(_stats(prompt_files))
    except Exception as exc:  # noqa: BLE001 - fail closed, but say why once
        _log_reuse_refusal(exc)
        return None

    from helpers import files, plugins, projects

    # `SecretsPrompt` renders aliases from `usr/.env`, and the settings extension reads
    # `usr/settings.json`; MCP instructions come from settings too. Neither write path
    # bumps `get_config_write_version`, so they must be statted explicitly.
    secret_files = [
        files.get_abs_path("usr", ".env"),
        files.get_abs_path("usr", "secrets.env"),
        files.get_abs_path("usr", "settings.json"),
    ]

    # `_11_tools_prompt` also renders the tool policy (blocked tools), the per-tool
    # prompt kwargs, and the live MCP tool names. `_mcp_tools` is agent-cached (~0 ms)
    # and the policy read is ~2.4 ms, so these are affordable and they close the one
    # input that changes without any file write.
    from helpers import responses_tools, tool_policy

    try:
        tool_policy_repr = repr(tool_policy.get_policy(agent))
    except Exception as exc:  # noqa: BLE001
        _log_reuse_refusal(exc)
        return None
    try:
        mcp_names = tuple(sorted(str(name) for name, _ in responses_tools._mcp_tools(agent)))
    except Exception:
        mcp_names = ()
    get_data = getattr(agent, "get_data", None)
    tool_kwargs = repr(get_data("_tool_prompt_kwargs")) if callable(get_data) else ""

    # Process-env switches the tools/skills prompts read directly (`os.environ`), which
    # a stat of `usr/.env` cannot observe.
    env_switches = tuple(
        str(_os.environ.get(k, ""))
        for k in (
            "A0_COMPACT_TOOLS",
            "A0_COMPACT_TOOLS_LIMIT",
            "A0_COMPACT_TOOLS_EXEMPT",
            "A0_COMPACT_SKILLS_AT",
        )
    )

    # device_canvas injects a paragraph only while the agent holds a device grant; the
    # grant lives in process memory, so it needs an explicit check rather than a stat.
    try:
        from usr.plugins.device_canvas.helpers import runtime as _device_runtime

        device_grant = bool(_device_runtime.authority(agent))
    except Exception:
        device_grant = False

    context = getattr(agent, "context", None)
    context_data = getattr(context, "data", None) or {}
    integration_keys = _integration_context_keys()
    return (
        str(getattr(getattr(agent, "config", None), "profile", "") or ""),
        str(projects.get_context_project_name(context) or "") if context else "",
        str(getattr(getattr(agent, "config", None), "chat_model", "") or ""),
        _EPOCH,
        plugins.get_config_write_version(),
        prompt_stats,
        tuple(_stats(skill_files)),
        tuple(_stats(plugin_files)),
        tuple(_stats([behavior_file])) if behavior_file else (),
        tuple(_stats(promptinclude_files)),
        tuple(_stats(secret_files)),
        tuple(_stats(_project_prompt_files(agent))),
        tool_policy_repr,
        tool_kwargs,
        mcp_names,
        env_switches,
        device_grant,
        tuple(repr(context_data.get(k)) for k in integration_keys),
        classes,
    )


def get_reused_system_prompt(agent, signature=None):
    """Return `(prompt, replacements)` when this turn may reuse the last build.

    `signature` may be passed in when the caller already computed it this turn -- the
    signature costs ~25 ms, so `prepare_prompt` computes it once and uses it for both
    the lookup and the store.
    """
    if signature is None:
        signature = system_prompt_reuse_signature(agent)
    if signature is None:
        return None
    store = getattr(agent, "data", {}).get(REUSE_STORE_KEY)
    if not isinstance(store, dict) or store.get("signature") != signature:
        return None
    prompt = store.get("prompt")
    if not isinstance(prompt, list) or not prompt:
        return None
    replacements = store.get("replacements")
    protocol = store.get("protocol")
    return (
        list(prompt),
        dict(replacements if isinstance(replacements, dict) else {}),
        dict(protocol if isinstance(protocol, dict) else {}),
    )


def store_reused_system_prompt(
    agent, prompt, replacements, protocol=None, signature=None
) -> None:
    if signature is None:
        signature = system_prompt_reuse_signature(agent)
    if signature is None:
        return
    data = getattr(agent, "data", None)
    if isinstance(data, dict):
        data[REUSE_STORE_KEY] = {
            "signature": signature,
            "prompt": list(prompt),
            "replacements": dict(replacements or {}),
            # `_14_project_prompt` is the only writer of these keys; a reuse hit never
            # runs it, so the protocol block must be replayed or the request silently
            # loses the project instructions and the AGENTS.md chain.
            "protocol": {
                k: v
                for k, v in (protocol or {}).items()
                if k in PROTOCOL_PERSISTENT_KEYS
            },
        }
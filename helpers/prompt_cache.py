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

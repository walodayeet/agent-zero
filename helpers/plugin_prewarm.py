"""Warm heavy prompt-path imports in a background thread at startup.

The first turn after a restart pays for importing every plugin module that
contributes to the system prompt, history hooks and tool policies. Those imports
are process-wide one-time costs, so warming them at boot keeps the first user turn
as fast as later ones. Discovery only — hooks are not executed, so no behavior
runs at startup.

Disabled with ``A0_PREWARM_EXTENSIONS=0``; skipped under pytest.
"""

from __future__ import annotations

import os
import threading

POINTS = (
    "system_prompt",
    "monologue_start",
    "monologue_end",
    "message_loop_prompts_before",
    "message_loop_prompts_after",
    "tool_execute_before",
    "tool_execute_after",
    "hist_add_before",
)

_STARTED = False
_LOCK = threading.Lock()


def enabled() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("A0_PREWARM_EXTENSIONS", "1") == "0":
        return False
    return True


def prewarm() -> dict:
    """Import extension classes and skill manifests; returns a small report."""
    from helpers import extension, skills

    report: dict[str, object] = {"points": {}, "skills": 0, "errors": []}
    for point in POINTS:
        try:
            classes = extension._get_extension_classes(point)
            report["points"][point] = len(classes)  # type: ignore[index]
        except Exception as exc:
            report["errors"].append(f"{point}: {exc}")  # type: ignore[union-attr]
    try:
        report["skills"] = len(skills.list_skills() or [])
    except Exception as exc:
        report["errors"].append(f"skills: {exc}")  # type: ignore[union-attr]

    # First-turn cold caches: model presets (YAML parse), plugin manifests
    # (plugin.yaml), tool-schema helpers and tool policy tables. All are pure
    # parses of on-disk files, so warming them at boot costs one daemon thread
    # instead of the first user turn.
    try:
        from plugins._model_config.helpers.model_config import get_presets

        report["presets"] = len(get_presets() or [])
    except Exception as exc:
        report["errors"].append(f"presets: {exc}")  # type: ignore[union-attr]
    try:
        from helpers import plugins

        plugins.get_enabled_plugin_paths(None)
        for plugin in plugins.get_plugins_list() or []:
            plugins.get_plugin_meta(plugin)
    except Exception as exc:
        report["errors"].append(f"plugin_meta: {exc}")  # type: ignore[union-attr]
    try:
        from helpers import responses_tools  # noqa: F401 - import cost only
    except Exception as exc:
        report["errors"].append(f"tool_schema: {exc}")  # type: ignore[union-attr]
    return report


def start() -> bool:
    """Start the one-shot warmer; returns True when a thread was started."""
    global _STARTED
    if not enabled():
        return False
    with _LOCK:
        if _STARTED:
            return False
        _STARTED = True

    def _run() -> None:
        try:
            prewarm()
        except Exception:
            pass

    threading.Thread(target=_run, name="a0-plugin-prewarm", daemon=True).start()
    return True

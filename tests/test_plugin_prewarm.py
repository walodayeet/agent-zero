"""Startup prewarm: discovery-only, env-gated, never raises."""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import plugin_prewarm


def test_disabled_under_pytest(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("A0_PREWARM_EXTENSIONS", "0")
    assert plugin_prewarm.enabled() is False
    assert plugin_prewarm.start() is False


def test_prewarm_reports_points_without_running_hooks(monkeypatch):
    calls = []

    from helpers import extension, skills

    monkeypatch.setattr(extension, "_get_extension_classes", lambda point: calls.append(point) or [object()])
    monkeypatch.setattr(skills, "list_skills", lambda: [1, 2, 3])

    report = plugin_prewarm.prewarm()
    assert set(report["points"]) == set(plugin_prewarm.POINTS)
    assert report["skills"] == 3
    assert report["errors"] == []
    assert "system_prompt" in calls


def test_start_is_idempotent(monkeypatch):
    from helpers import plugin_prewarm as module

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("A0_PREWARM_EXTENSIONS", "1")
    monkeypatch.setattr(module, "prewarm", lambda: {})
    monkeypatch.setattr(module, "_STARTED", False)
    assert module.start() is True
    assert module.start() is False

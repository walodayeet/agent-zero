"""A sandbox destination must not be advertised without the PRoot runtime.

`_sandboxing` is `always_enabled: true`, so a `.toggle-0` cannot disable it
(helpers/plugins.py short-circuits on `meta.always_enabled`). The plugin used to
insert a `"default"` sandbox destination unconditionally. On a bare-metal Linux
install there is no `/usr/local/bin/a0-proot`, so the agent picked that
destination first on every command, failed with "Install the A0 PRoot CoW
runtime", and only then fell back to local -- a wasted model call per turn.

The hook now degrades: with no usable PRoot it offers nothing, leaving `local`.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from plugins._code_execution.helpers.destinations import ExecutionDestination


class _Ctx:
    id = "dest-test"
    data: dict = {}

    def get_data(self, key, default=None):
        return default

    def set_data(self, key, value):
        pass


class _Agent:
    def __init__(self) -> None:
        self.context = _Ctx()
        self.config = type("C", (), {"profile": ""})()

    def get_data(self, key, default=None):
        return None

    def set_data(self, key, value):
        pass


def test_no_sandbox_destination_without_proot(monkeypatch):
    from plugins._sandboxing.helpers import bootstrap

    monkeypatch.setattr(bootstrap, "ready", lambda executable: False)

    from plugins._code_execution.helpers.destinations import (
        get_code_execution_destinations,
    )

    destinations = asyncio.run(get_code_execution_destinations(_Agent()))

    sandboxes = [d for d in destinations if d.kind == "sandbox"]
    assert sandboxes == [], (
        "a sandbox destination must not be offered when the PRoot runtime is "
        "missing; the agent would fail on it before falling back"
    )
    assert any(d.kind == "local" for d in destinations), "local must remain available"


def test_sandbox_destination_is_offered_when_proot_ready(monkeypatch):
    from plugins._sandboxing.helpers import bootstrap

    monkeypatch.setattr(bootstrap, "ready", lambda executable: True)

    from plugins._code_execution.helpers.destinations import (
        get_code_execution_destinations,
    )

    destinations = asyncio.run(get_code_execution_destinations(_Agent()))

    assert any(d.kind == "sandbox" for d in destinations), (
        "when PRoot is installed the sandbox destination must still be offered"
    )

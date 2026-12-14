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


def _runtime_ready(
    monkeypatch, *, ready: bool = True, installable: bool = False, acl: bool = True
) -> None:
    from plugins._sandboxing.helpers import bootstrap
    from plugins._sandboxing.helpers import runtime as sandbox_runtime

    monkeypatch.setattr(bootstrap, "ready", lambda executable: ready)
    monkeypatch.setattr(bootstrap, "installable", lambda executable: installable)
    monkeypatch.setattr(bootstrap, "acl_available", lambda: acl)
    monkeypatch.setattr(sandbox_runtime.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_runtime.os, "geteuid", lambda: 0)


def _manager_with_proot(path: Path = Path("/nonexistent/a0-proot")):
    return type("M", (), {"config": type("C", (), {"proot": path})()})()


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
    _runtime_ready(monkeypatch, ready=False)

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
    local = next(d for d in destinations if d.kind == "local")
    assert "not isolated" in local.description
    assert "availability does not grant permission" in local.description


def test_sandbox_destination_is_offered_when_proot_ready(monkeypatch):
    _runtime_ready(monkeypatch, ready=True)

    from plugins._code_execution.helpers.destinations import (
        get_code_execution_destinations,
    )

    destinations = asyncio.run(get_code_execution_destinations(_Agent()))

    assert any(d.kind == "sandbox" for d in destinations), (
        "when PRoot is installed the sandbox destination must still be offered"
    )


def test_sandbox_destination_is_offered_when_proot_is_lazily_installable(monkeypatch):
    _runtime_ready(monkeypatch, ready=False, installable=True)

    from plugins._code_execution.helpers.destinations import (
        get_code_execution_destinations,
    )

    destinations = asyncio.run(get_code_execution_destinations(_Agent()))

    assert any(d.kind == "sandbox" for d in destinations), (
        "a supported root host must still offer lazy sandbox creation before "
        "the PRoot runtime is built"
    )
    local = next(d for d in destinations if d.kind == "local")
    assert "No sandbox is available" not in local.description


def test_unavailable_reason_allows_supported_lazy_install(monkeypatch):
    from plugins._sandboxing.helpers import runtime as sandbox_runtime

    _runtime_ready(monkeypatch, ready=False, installable=True)
    assert (
        sandbox_runtime.unavailable_reason(manager=_manager_with_proot()) is None
    )


def test_bootstrap_installable_requires_root_default_path_and_recipe(monkeypatch):
    from pathlib import Path

    from plugins._sandboxing.helpers import bootstrap

    default = Path("/usr/local/bin/a0-proot")
    monkeypatch.setattr(bootstrap.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        bootstrap.shutil, "which", lambda name: "/usr/bin/apt-get"
    )
    assert bootstrap.installable(default) is True
    assert bootstrap.installable(Path("/opt/custom-a0-proot")) is False
    monkeypatch.setattr(bootstrap.os, "geteuid", lambda: 1000)
    assert bootstrap.installable(default) is False


def test_bootstrap_installable_requires_apt_get(monkeypatch):
    from pathlib import Path

    from plugins._sandboxing.helpers import bootstrap

    default = Path("/usr/local/bin/a0-proot")
    monkeypatch.setattr(bootstrap.os, "geteuid", lambda: 0)
    monkeypatch.setattr(bootstrap.shutil, "which", lambda name: None)
    assert bootstrap.installable(default) is False


def test_bootstrap_usable_matrix(monkeypatch):
    from pathlib import Path

    from plugins._sandboxing.helpers import bootstrap

    default = Path("/usr/local/bin/a0-proot")
    monkeypatch.setattr(bootstrap, "ready", lambda executable: True)
    monkeypatch.setattr(bootstrap, "acl_available", lambda: True)
    assert bootstrap.usable(default) is True
    monkeypatch.setattr(bootstrap, "acl_available", lambda: False)
    assert bootstrap.usable(default) is False, (
        "a ready binary without setfacl cannot run sandboxes and ensure() will not repair it"
    )
    monkeypatch.setattr(bootstrap, "ready", lambda executable: False)
    monkeypatch.setattr(bootstrap, "installable", lambda executable: True)
    assert bootstrap.usable(default) is True


def test_discovery_runs_no_subprocess_or_package_command(monkeypatch):
    from pathlib import Path

    from plugins._sandboxing.helpers import bootstrap

    default = Path("/usr/local/bin/a0-proot")
    monkeypatch.setattr(bootstrap.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        bootstrap.shutil, "which", lambda name: "/usr/bin/apt-get"
    )

    def _no_subprocess(*args, **kwargs):
        raise AssertionError("discovery must not run a subprocess")

    monkeypatch.setattr(bootstrap.subprocess, "run", _no_subprocess)
    assert bootstrap.installable(default) is True
    assert bootstrap.usable(default) is True


def test_unavailable_reason_requires_root(monkeypatch):
    from plugins._sandboxing.helpers import runtime as sandbox_runtime

    monkeypatch.setattr(sandbox_runtime.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_runtime.os, "geteuid", lambda: 1000)
    assert "root" in sandbox_runtime.unavailable_reason(manager=_manager_with_proot())


def test_unavailable_reason_requires_proot_and_acl(monkeypatch):
    from plugins._sandboxing.helpers import bootstrap
    from plugins._sandboxing.helpers import runtime as sandbox_runtime

    _runtime_ready(monkeypatch, ready=False)
    assert "PRoot copy-on-write runtime" in sandbox_runtime.unavailable_reason(
        manager=_manager_with_proot()
    )

    monkeypatch.setattr(bootstrap, "ready", lambda executable: True)
    monkeypatch.setattr(bootstrap, "acl_available", lambda: False)
    assert "setfacl" in sandbox_runtime.unavailable_reason(
        manager=_manager_with_proot()
    )

    monkeypatch.setattr(bootstrap, "acl_available", lambda: True)
    assert (
        sandbox_runtime.unavailable_reason(manager=_manager_with_proot()) is None
    )

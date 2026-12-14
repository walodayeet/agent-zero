from __future__ import annotations

import asyncio
import shlex
import sys
from types import SimpleNamespace

import pytest

from helpers import runtime
from plugins._sandboxing.helpers import runtime as sandbox_runtime
from plugins._code_execution.helpers import destinations as destination_helper
from plugins._code_execution.helpers.destinations import ExecutionDestination
from plugins._code_execution.tools import input as input_tool_module
from plugins._code_execution.tools.code_execution_tool import CodeExecution, State
from plugins._sandboxing.extensions.python.code_execution_destinations import (
    _10_sandboxes as sandbox_extension,
)
from plugins._sandboxing.extensions.python.code_execution_destinations import (
    _20_host as host_extension,
)


def test_named_missing_destination_is_lazy_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    async def only_local(agent):
        return [ExecutionDestination("local", "local", "Local", "Local")]

    monkeypatch.setattr(destination_helper, "get_code_execution_destinations", only_local)
    monkeypatch.setattr(
        sandbox_runtime, "unavailable_reason", lambda agent=None, manager=None: None
    )
    result = asyncio.run(
        destination_helper.resolve_code_execution_destination(None, "research")
    )
    assert result.kind == "sandbox"
    assert result.target == "research"
    assert result.status == "missing"


def test_named_sandbox_rejected_before_dispatch_when_runtime_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def only_local(agent):
        return [ExecutionDestination("local", "local", "Local", "Local")]

    monkeypatch.setattr(destination_helper, "get_code_execution_destinations", only_local)
    monkeypatch.setattr(
        sandbox_runtime,
        "unavailable_reason",
        lambda agent=None, manager=None: "PRoot copy-on-write runtime not found",
    )
    with pytest.raises(ValueError) as caught:
        asyncio.run(
            destination_helper.resolve_code_execution_destination(None, "research")
        )
    message = str(caught.value)
    assert "not available" in message
    assert "PRoot copy-on-write runtime not found" in message
    assert 'destination="local"' in message
    assert "not isolated" in message


def test_dispatch_without_destination_never_runs_locally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def only_local(agent):
        return [ExecutionDestination("local", "local", "Local", "Local")]

    monkeypatch.setattr(destination_helper, "get_code_execution_destinations", only_local)
    tool = object.__new__(CodeExecution)
    tool.agent = SimpleNamespace()
    tool.args = {"runtime": "terminal", "code": "printf must-not-run"}
    tool.log = None
    response = asyncio.run(tool._execute(None))
    assert 'destination="local"' in response.message
    assert "not available" in response.message


def test_default_error_does_not_offer_an_unlisted_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def only_host(agent):
        return [ExecutionDestination("host", "host", "Host", "Host", status="connected")]

    monkeypatch.setattr(destination_helper, "get_code_execution_destinations", only_host)
    with pytest.raises(ValueError, match="no usable local destination"):
        asyncio.run(destination_helper.resolve_code_execution_destination(None, "default"))


def test_unavailable_reserved_destinations_do_not_create_same_named_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def only_local(agent):
        return [ExecutionDestination("local", "local", "Local", "Local")]

    monkeypatch.setattr(destination_helper, "get_code_execution_destinations", only_local)
    with pytest.raises(ValueError, match="not currently available"):
        asyncio.run(destination_helper.resolve_code_execution_destination(None, "host"))
    with pytest.raises(ValueError, match='explicitly pass destination="local"'):
        asyncio.run(destination_helper.resolve_code_execution_destination(None, "default"))
    with pytest.raises(ValueError, match="not isolated"):
        asyncio.run(destination_helper.resolve_code_execution_destination(None, ""))
    assert asyncio.run(destination_helper.resolve_code_execution_destination(None, "local")).kind == "local"


def test_local_description_marks_native_host_without_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_extensions(*args, **kwargs):
        return None

    monkeypatch.setattr(
        destination_helper, "local_destination_disabled", lambda agent: False
    )
    monkeypatch.setattr(destination_helper, "call_extensions_async", no_extensions)
    values = asyncio.run(destination_helper.get_code_execution_destinations(None))
    assert [value.id for value in values] == ["local"]
    assert "not isolated" in values[0].description
    assert "availability does not grant permission" in values[0].description


def test_local_description_unchanged_when_sandbox_is_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def add_sandbox(name, agent=None, destinations=None):
        destinations.append(
            ExecutionDestination(
                "default", "sandbox", "Default", "Default sandbox",
                target="default", status="default",
            )
        )

    monkeypatch.setattr(
        destination_helper, "local_destination_disabled", lambda agent: False
    )
    monkeypatch.setattr(destination_helper, "call_extensions_async", add_sandbox)
    values = asyncio.run(destination_helper.get_code_execution_destinations(None))
    local = next(value for value in values if value.id == "local")
    assert "prefer a listed sandbox" in local.description
    assert "No sandbox is available" not in local.description


def test_local_status_is_unavailable_when_legacy_ssh_disables_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_extensions(*args, **kwargs):
        return None

    monkeypatch.setattr(destination_helper, "call_extensions_async", no_extensions)
    monkeypatch.setattr(
        destination_helper, "local_destination_disabled", lambda agent: True
    )
    values = asyncio.run(destination_helper.get_code_execution_destinations(None))
    local = values[0]
    assert local.status == "unavailable"
    assert "legacy SSH" in local.description


def test_local_destination_disabled_reads_legacy_ssh_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from helpers import plugins

    monkeypatch.setattr(
        plugins,
        "get_plugin_config",
        lambda name, agent=None: {"ssh_enabled": "true"},
    )
    assert destination_helper.local_destination_disabled(None) is True
    monkeypatch.setattr(
        plugins,
        "get_plugin_config",
        lambda name, agent=None: {"ssh_enabled": False},
    )
    assert destination_helper.local_destination_disabled(None) is False


def test_destination_guidance_without_default_requires_explicit_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins._sandboxing.extensions.python.message_loop_prompts_after import (
        _70_include_code_execution_destinations as guidance_extension,
    )

    class _PromptAgent:
        def read_prompt(self, file, **kwargs):
            return f"FILE={file}\n{kwargs['destination_guidance']}"

    async def only_local(agent):
        return [ExecutionDestination("local", "local", "Local", "Local")]

    monkeypatch.setattr(
        guidance_extension, "get_code_execution_destinations", only_local
    )
    loop_data = type("LoopData", (), {"extras_temporary": {}})()
    asyncio.run(
        guidance_extension.IncludeCodeExecutionDestinations(_PromptAgent()).execute(
            loop_data=loop_data
        )
    )
    text = loop_data.extras_temporary["code_execution_destinations"]
    assert 'destination="local"' in text
    assert "THIS HOST" in text
    assert "authorized workspace" in text
    assert "not isolated" in text.lower()
    assert "fresh writable copy" in text
    assert "requires isolation" in text
    assert "named temporary sandbox" not in text


def test_destination_guidance_omits_local_when_it_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins._sandboxing.extensions.python.message_loop_prompts_after import (
        _70_include_code_execution_destinations as guidance_extension,
    )

    class _PromptAgent:
        def read_prompt(self, file, **kwargs):
            return kwargs["destination_guidance"]

    async def local_unavailable(agent):
        return [
            ExecutionDestination("local", "local", "Local", "Local", status="unavailable"),
            ExecutionDestination("host", "host", "Host", "Host", status="connected"),
        ]

    monkeypatch.setattr(
        guidance_extension, "get_code_execution_destinations", local_unavailable
    )
    loop_data = type("LoopData", (), {"extras_temporary": {}})()
    asyncio.run(
        guidance_extension.IncludeCodeExecutionDestinations(_PromptAgent()).execute(
            loop_data=loop_data
        )
    )
    text = loop_data.extras_temporary["code_execution_destinations"]
    assert 'destination="local"' not in text
    assert "no sandbox or usable local destination" in text.lower()


def test_default_guidance_omits_local_when_it_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins._sandboxing.extensions.python.message_loop_prompts_after import (
        _70_include_code_execution_destinations as guidance_extension,
    )

    class _PromptAgent:
        def read_prompt(self, file, **kwargs):
            return kwargs["destination_guidance"]

    async def default_without_local(agent):
        return [
            ExecutionDestination(
                "default", "sandbox", "Default", "Default sandbox",
                target="default", status="default",
            ),
            ExecutionDestination("local", "local", "Local", "Local", status="unavailable"),
        ]

    monkeypatch.setattr(
        guidance_extension, "get_code_execution_destinations", default_without_local
    )
    loop_data = type("LoopData", (), {"extras_temporary": {}})()
    asyncio.run(
        guidance_extension.IncludeCodeExecutionDestinations(_PromptAgent()).execute(
            loop_data=loop_data
        )
    )
    text = loop_data.extras_temporary["code_execution_destinations"]
    assert "default isolated sandbox" in text
    assert "`local` runs" not in text
    assert "not isolated" not in text


def test_sandbox_extension_advertises_default_and_all_managed_sandboxes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sandbox_runtime, "unavailable_reason", lambda **kwargs: None
    )
    monkeypatch.setattr(sandbox_extension, "defaults", lambda agent=None: ("default", "temporary", "host"))
    monkeypatch.setattr(
        sandbox_extension,
        "get_manager",
        lambda agent=None: SimpleNamespace(
            list=lambda: [
                SimpleNamespace(service=False, name="default", sandbox_type="temporary", network="host", status="running"),
                SimpleNamespace(service=False, name="research", sandbox_type="permanent", network="none", status="stopped"),
            ]
        ),
    )
    values = [ExecutionDestination("local", "local", "Local", "Local")]
    asyncio.run(sandbox_extension.IncludeSandboxDestinations(None).execute(values))
    assert [value.id for value in values] == ["default", "local", "research"]
    assert values[-1].target == "research"
    assert values[-1].status == "stopped"


def test_host_extension_only_advertises_enabled_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import plugins._a0_connector.helpers.remote_tool_prompts as prompts

    agent = SimpleNamespace(context=SimpleNamespace(id="chat-1"))
    values: list[ExecutionDestination] = []
    monkeypatch.setattr(
        prompts,
        "remote_tool_prompt_availability",
        lambda context_id: {"code_execution_remote": False},
    )
    host_extension.IncludeConnectedHostDestination(agent).execute(values)
    assert values == []
    monkeypatch.setattr(
        prompts,
        "remote_tool_prompt_availability",
        lambda context_id: {"code_execution_remote": True},
    )
    host_extension.IncludeConnectedHostDestination(agent).execute(values)
    assert [(value.id, value.kind) for value in values] == [("host", "host")]


def test_code_execution_session_keys_include_destination() -> None:
    tool = object.__new__(CodeExecution)
    tool.destination = ExecutionDestination(
        "default", "sandbox", "Default", "Default sandbox", target="default"
    )
    tool.state = State(shells={})
    assert tool._session_key(0) == "default:0"
    tool.destination = ExecutionDestination("local", "local", "Local", "Local")
    assert tool._session_key(0) == 0


@pytest.mark.parametrize("destination,windows", [
    ("local", False), ("sandbox", False), ("local", True),
])
def test_python_execution_uses_destination_interpreter(
    monkeypatch: pytest.MonkeyPatch, destination: str, windows: bool,
) -> None:
    tool = object.__new__(CodeExecution)
    tool.destination = ExecutionDestination(destination, destination, destination, destination)
    monkeypatch.setattr(sys, "executable", "/runtime with spaces/bin/python")
    monkeypatch.setattr(runtime, "is_windows", lambda: windows)

    async def capture(_cfg, _session, command, _reset, _prefix):
        return command

    monkeypatch.setattr(tool, "terminal_session", capture)
    monkeypatch.setattr(tool, "format_command_for_output", lambda command: command)
    command = asyncio.run(tool.execute_python_code({}, 0, "import flask"))

    assert shlex.split(command) == (
        [sys.executable, "-m", "IPython"]
        if destination == "local" and not windows else ["ipython"]
    ) + ["-c", "import flask"]


def test_host_input_reuses_terminal_transport_without_model_supplied_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class FakeCodeExecution:
        def __init__(self, agent, name, method, args, message, loop_data):
            captured["args"] = args
            self.log = None

        async def execute(self, **kwargs):
            captured["kwargs"] = kwargs
            captured["allow_running"] = self.allow_running
            return SimpleNamespace(message="ok")

    monkeypatch.setattr(input_tool_module, "CodeExecution", FakeCodeExecution)
    tool = object.__new__(input_tool_module.Input)
    tool.args = {"destination": "host", "session": 4}
    from helpers import tool_policy
    monkeypatch.setattr(tool_policy, "ensure_tool_allowed", lambda *args, **kwargs: None)
    monkeypatch.setattr(tool_policy, "ensure_retired_host_tool_allowed", lambda *args, **kwargs: None)
    tool.agent = SimpleNamespace()
    tool.message = None
    tool.loop_data = None
    tool.log = None

    asyncio.run(tool.execute(keyboard="Y"))

    assert captured["args"] == {
        "runtime": "terminal",
        "code": "Y",
        "session": 4,
        "destination": "host",
    }
    assert captured["allow_running"] is True


@pytest.mark.parametrize(
    "destination, session, expected",
    [
        (ExecutionDestination("default", "sandbox", "Default", "", target="work"), None, ("Sandbox work", 0)),
        (ExecutionDestination("research", "sandbox", "Research", "", target="research"), 3, ("Sandbox research", 3)),
        (ExecutionDestination("local", "local", "Agent Zero system", ""), 0, ("Agent Zero system", 0)),
    ],
)
def test_execution_logs_resolved_destination_and_session(monkeypatch, destination, session, expected):
    from helpers.log import Log
    from plugins._code_execution.tools import code_execution_tool

    async def resolve(agent, requested):
        return destination

    async def execute_terminal(*args, **kwargs):
        return "done"

    agent = SimpleNamespace(handle_intervention=lambda: asyncio.sleep(0))
    tool = object.__new__(CodeExecution)
    tool.agent = agent
    tool.args = {"runtime": "terminal", "code": "echo test"}
    if session is not None:
        tool.args["session"] = session
    tool.log = Log().log(type="code_exe", kvps=tool.args)
    monkeypatch.setattr(code_execution_tool, "resolve_code_execution_destination", resolve)
    monkeypatch.setattr(code_execution_tool.plugins, "get_plugin_config", lambda *args, **kwargs: {})
    monkeypatch.setattr(code_execution_tool, "_parse_config", lambda config: {})
    monkeypatch.setattr(tool, "execute_terminal_command", execute_terminal)

    asyncio.run(tool._execute(None))

    assert (tool.log.kvps["execution_destination"], tool.log.kvps["session"]) == expected
    assert tool.log.kvps["code"] == "echo test"

"""Windows quoting invariant shared by the two command-string call sites.

A command string that contains a space, a backslash path, and a single quote
must survive untranslated on Windows:

- MCP stdio configs split the command line themselves, so the executable path
  and its arguments must come back exactly as written.
- The code execution tool builds a shell command, so the model's source must
  reach the interpreter byte-identically without relying on POSIX quoting.
"""

from __future__ import annotations

import asyncio
import base64
import re
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from helpers import mcp_handler, runtime
from plugins._code_execution.tools import code_execution_tool
from plugins._code_execution.tools.code_execution_tool import CodeExecution

# Space + backslash path + single quote, the three Windows-hostile characters.
WINDOWS_EXECUTABLE = r"C:\Program Files\nodejs\npx.cmd"
WINDOWS_ARGUMENT = r"C:\Users\me\My Tools\it's server.js"
WINDOWS_COMMAND = f'"{WINDOWS_EXECUTABLE}" -y "{WINDOWS_ARGUMENT}"'

PYTHON_SOURCE = "print(\"it's C:\\\\Program Files\\\\My App\")\nvalue = 1 + 1\n"
NODE_SOURCE = "console.log(\"it's C:\\\\Program Files\\\\My App\");\n"


def _b64_from(command: str, opener: str) -> str:
    match = re.search(re.escape(opener) + r"([A-Za-z0-9+/=]+)", command)
    assert match, f"no base64 payload in: {command}"
    return match.group(1)


def test_windows_split_dispatches_to_native_os_tokenizer(monkeypatch):
    assert hasattr(mcp_handler, "_windows_command_line_to_argv"), (
        "Windows stdio splitting must dispatch to CommandLineToArgvW"
    )
    calls: list[str] = []

    def fake_native(command_line: str) -> list[str]:
        calls.append(command_line)
        return [WINDOWS_EXECUTABLE, "-y", WINDOWS_ARGUMENT]

    monkeypatch.setattr(
        mcp_handler, "_windows_command_line_to_argv", fake_native, raising=False
    )

    executable, args = mcp_handler._split_stdio_command(
        WINDOWS_COMMAND, is_windows=True
    )

    assert calls == [WINDOWS_COMMAND]
    assert executable == WINDOWS_EXECUTABLE
    assert args == ["-y", WINDOWS_ARGUMENT]


def test_mcp_stdio_arg_fragment_preserves_windows_path(monkeypatch):
    calls: list[str] = []

    def fake_native(command_line: str) -> list[str]:
        calls.append(command_line)
        return [mcp_handler._WINDOWS_ARGV_PROGRAM, WINDOWS_ARGUMENT]

    monkeypatch.setattr(
        mcp_handler, "_windows_command_line_to_argv", fake_native, raising=False
    )

    assert mcp_handler._split_stdio_arg_fragment(
        WINDOWS_ARGUMENT, is_windows=True
    ) == [WINDOWS_ARGUMENT]
    assert calls == [f"{mcp_handler._WINDOWS_ARGV_PROGRAM} {WINDOWS_ARGUMENT}"]


def test_mcp_stdio_split_keeps_posix_behavior(monkeypatch):
    def fail(command_line: str) -> list[str]:
        raise AssertionError("CommandLineToArgvW must not run for POSIX command lines")

    monkeypatch.setattr(
        mcp_handler, "_windows_command_line_to_argv", fail, raising=False
    )

    executable, args = mcp_handler._split_stdio_command(
        "npx -y @scope/server", is_windows=False
    )

    assert executable == "npx"
    assert args == ["-y", "@scope/server"]


def test_windows_python_command_round_trips_source(monkeypatch):
    monkeypatch.setattr(runtime, "is_windows", lambda: True)

    command = code_execution_tool._windows_code_command(WINDOWS_EXECUTABLE, PYTHON_SOURCE)

    # A leading quoted token is a PowerShell string literal without the call operator.
    assert command.startswith(f'& "{WINDOWS_EXECUTABLE}" ')
    payload = _b64_from(command, "base64.b64decode('")
    assert base64.b64decode(payload).decode("utf-8") == PYTHON_SOURCE
    # No POSIX single-quote escaping idiom leaks into the Windows command.
    assert "'\"'\"'" not in command


def test_node_eval_accepts_raw_and_base64_payloads():
    """node_eval.js must keep raw-argv behavior and gain the b64: form."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    script = code_execution_tool.files.get_abs_path("docker/run/fs/exe/node_eval.js")

    raw = subprocess.run([node, script, "1+1"], capture_output=True, text=True)
    encoded = subprocess.run(
        [node, script, "b64:" + base64.b64encode(b"1+1").decode("ascii")],
        capture_output=True,
        text=True,
    )

    assert raw.stdout.strip() == encoded.stdout.strip() == "Out[1]: 2"


def test_windows_node_command_round_trips_source():
    node_eval = r"C:\Program Files\agent-zero\node_eval.js"
    command = code_execution_tool._windows_node_command(
        r"C:\Program Files\nodejs\node.exe", node_eval, NODE_SOURCE
    )

    payload = _b64_from(command, '"b64:')
    assert base64.b64decode(payload).decode("utf-8") == NODE_SOURCE
    # The shared harness is still the entry point, so vm/require/Out[1] semantics match POSIX.
    assert command.startswith('& "C:\\Program Files\\nodejs\\node.exe" ')
    assert node_eval in command
    assert "'\"'\"'" not in command


def _tool_for(destination_kind: str) -> tuple[CodeExecution, dict[str, str]]:
    tool = object.__new__(CodeExecution)
    tool.format_command_for_output = lambda code: ""
    tool._destination = lambda: SimpleNamespace(kind=destination_kind)
    captured: dict[str, str] = {}

    async def fake_terminal_session(cfg, session, command, reset=False, prefix="", timeouts=None):
        captured["command"] = command
        return "ok"

    tool.terminal_session = fake_terminal_session
    return tool, captured


@pytest.mark.parametrize(
    "is_windows, destination_kind",
    [(True, "local"), (False, "local"), (False, "sandbox"), (True, "ssh")],
)
def test_python_execution_branches_by_destination(
    monkeypatch, is_windows, destination_kind
):
    monkeypatch.setattr(runtime, "is_windows", lambda: is_windows)
    tool, captured = _tool_for(destination_kind)

    asyncio.run(tool.execute_python_code({}, 0, PYTHON_SOURCE))

    if is_windows and destination_kind == "local":
        payload = _b64_from(captured["command"], "base64.b64decode('")
        assert base64.b64decode(payload).decode("utf-8") == PYTHON_SOURCE
        return
    runner = (
        f"{shlex.quote(sys.executable)} -m IPython"
        if destination_kind == "local"
        else "ipython"
    )
    assert captured["command"] == f"{runner} -c {shlex.quote(PYTHON_SOURCE)}"


@pytest.mark.parametrize(
    "is_windows, destination_kind, expected",
    [
        (True, "local", "b64"),
        (False, "local", "node_eval.js"),
        (False, "sandbox", "node -e "),
    ],
)
def test_node_execution_branches_by_destination(
    monkeypatch, is_windows, destination_kind, expected
):
    monkeypatch.setattr(runtime, "is_windows", lambda: is_windows)
    tool, captured = _tool_for(destination_kind)

    asyncio.run(tool.execute_nodejs_code({}, 0, NODE_SOURCE))

    if expected == "b64":
        assert '"b64:' in captured["command"]
    else:
        assert expected in captured["command"]


def test_os_release_id_is_empty_on_windows(monkeypatch):
    from helpers import system_packages

    monkeypatch.setattr(system_packages.os, "name", "nt")
    assert system_packages._os_release_id() == ""


def test_os_release_id_survives_missing_os_release(monkeypatch):
    from helpers import system_packages

    def missing():
        raise OSError(2, "Unable to read os-release")

    monkeypatch.setattr(system_packages.os, "name", "posix")
    monkeypatch.setattr(system_packages.platform, "freedesktop_os_release", missing)
    assert system_packages._os_release_id() == ""


def test_git_clone_decodes_utf8_under_ansi_locale(monkeypatch, tmp_path):
    """Git output is UTF-8; the ANSI code page on Windows would raise or mojibake."""
    from helpers import git

    captured: dict[str, object] = {}

    class _FakeResult:
        returncode = 1
        stdout = ""
        stderr = "fatal: branch \u201ccaf\u00e9-\u00f1\u201d \u00fcnknown"

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        return _FakeResult()

    monkeypatch.setattr(git.subprocess, "run", fake_run)
    monkeypatch.setattr(git, "Repo", lambda dest: dest)

    with pytest.raises(Exception) as excinfo:
        git.clone_repo("https://example.invalid/x.git", str(tmp_path / "clone"))

    assert captured["encoding"] == "utf-8"
    assert captured["errors"] == "replace"
    assert "caf\u00e9-\u00f1" in str(excinfo.value)


def test_text_subprocess_sites_pin_utf8():
    """Every local-runtime text-mode subprocess must pin UTF-8, not the ANSI code page."""
    import inspect

    from helpers import cli_tunnel, git, self_update, system_packages, tailscale_tunnel

    sources = {
        "helpers/git.py": inspect.getsource(git),
        "helpers/self_update.py": inspect.getsource(self_update),
        "helpers/tailscale_tunnel.py": inspect.getsource(tailscale_tunnel),
        "helpers/system_packages.py": inspect.getsource(system_packages),
        "helpers/cli_tunnel.py": inspect.getsource(cli_tunnel),
    }
    for name, source in sources.items():
        for call in re.finditer(r"subprocess\.(?:run|Popen)\(", source):
            window = source[call.start(): call.start() + 800]
            if "text=True" not in window:
                continue
            assert 'encoding="utf-8"' in window, f"{name}: text-mode call without utf-8"

### code_execution_tool
run terminal, python, or nodejs commands in a destination listed in EXTRAS; `local` means direct host execution and is not isolated
args:
- `runtime`: `terminal`, `python`, `nodejs`, or `output`
- `destination`: execution target from EXTRAS; on a host without a sandbox, pass `local` for ordinary authorized work
- `code`: command or script code as a single string, required for `terminal`, `python`, and `nodejs`
- `session`: terminal session id; default `0`. Distinct session ids are independent terminals: concurrent calls on different sessions run in parallel, while calls on the SAME session are queued one after another (each session is one PTY). Use distinct sessions when you want independent commands to run at the same time.
- `reset`: kill a session before running; `true` or `false`
- `wait`: `true` (default) blocks for output; `false` starts the command in the background and returns a task id immediately
- `background`: same as `wait: false`; use it for long servers, builds and tests, then read the result with the `task` tool
rules:
- place the command or script in `code`
- use a named temporary sandbox for ad hoc tasks, development, builds, tests, and experiments when EXTRAS lists a sandbox destination, and reuse it for the task. Honor an explicitly requested or already assigned destination.
- save needed results outside a task sandbox before deleting it, or let the temporary sandbox expire after inactivity
- when EXTRAS lists no sandbox destination but lists an available local destination, ordinary authorized work on this host uses an explicit `destination=local` in an authorized workspace; it is not isolated. Stop and report the blocker if the task requires isolation.
- keep the same `destination` for a session's commands, output polls, interactive input, and reset
- for connected-host workflows, load the `host-code-execution` skill. Use `destination=host` only when the task requires the connected computer and that computer has enabled code execution. Use `input` with the same destination and session for terminal input.
- use `runtime=output` to poll running work
- use `input` for interactive terminal prompts
- if a session is stuck, call again with the same `session` and `reset=true`
- check dependencies before running code
- replace placeholder or demo data with real values before execution
- use `print()` or `console.log()` when you need explicit output
- do not interleave other tools while waiting
- treat trailing framework `[SYSTEM: ...]` info as execution status, not command output; use it to decide whether to wait, reset, rerun, or continue
- probe cwd files tools and dependencies before expensive commands
- split long work into small commands: inspect, prepare, run, verify
- for builds installs servers training and long tests, redirect logs and poll with `runtime=output`
- after timeout or pause, inspect logs and processes before deciding wait reset or stop
- never claim success from timeout partial output or a still-running command
- stop stale background processes you started before final response
- when exact output matters, verify file path line count bytes and content with commands
examples:
1 terminal command
~~~json
{
    "thoughts": [
        "Need to do...",
        "Need to install..."
    ],
    "headline": "Installing zip package via terminal",
    "tool_name": "code_execution_tool",
    "tool_args": {
        "runtime": "terminal",
        "session": 0,
        "reset": false,
        "code": "apt-get install zip"
    }
}
~~~

2 execute python code

~~~json
{
    "thoughts": [
        "Need to do...",
        "I can use...",
        "Then I can..."
    ],
    "headline": "Executing Python code to check current directory",
    "tool_name": "code_execution_tool",
    "tool_args": {
        "runtime": "python",
        "session": 0,
        "reset": false,
        "code": "import os\nprint(os.getcwd())"
    }
}
~~~

3 execute nodejs code

~~~json
{
    "thoughts": [
        "Need to do...",
        "I can use...",
        "Then I can..."
    ],
    "headline": "Executing Javascript code to check current directory",
    "tool_name": "code_execution_tool",
    "tool_args": {
        "runtime": "nodejs",
        "session": 0,
        "reset": false,
        "code": "console.log(process.cwd());"
    }
}
~~~

4 wait for output with long-running scripts
~~~json
{
    "thoughts": [
        "Waiting for program to finish..."
    ],
    "headline": "Waiting for long-running program to complete",
    "tool_name": "code_execution_tool",
    "tool_args": {
        "runtime": "output",
        "session": 0
    }
}
~~~

2 python snippet
~~~json
{
  "thoughts": ["A short Python check is faster than using the shell."],
  "headline": "Running Python snippet",
  "tool_name": "code_execution_tool",
  "tool_args": {
    "runtime": "python",
    "session": 0,
    "reset": false,
    "code": "import os\nprint(os.getcwd())"
  }
}
~~~

3 wait for running output
~~~json
{
  "thoughts": ["The previous command is still running, so I should poll for output."],
  "headline": "Waiting for command output",
  "tool_name": "code_execution_tool",
  "tool_args": {
    "runtime": "output",
    "session": 0
  }
}
~~~

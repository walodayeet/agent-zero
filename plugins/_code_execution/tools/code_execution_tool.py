import asyncio
import errno
import os
from dataclasses import dataclass
import re
import shlex
import time

from helpers.tool import Tool, Response, coerce_bool
from helpers.errors import RepairableException
from helpers import files, rfc_exchange, projects, runtime, secrets, settings
from helpers.print_style import PrintStyle
from helpers.strings import truncate_text as truncate_text_string
from helpers.messages import truncate_text as truncate_text_agent
from helpers import plugins

from plugins._code_execution.helpers.shell_local import LocalInteractiveSession
from plugins._code_execution.helpers import shell_pool
from plugins._code_execution.helpers.shell_ssh import SSHInteractiveSession


def _is_closed_pty_error(exc: BaseException) -> bool:
    if isinstance(exc, RuntimeError):
        message = str(exc)
        if "TTYSpawn PTY is closed" in message or "TTYSpawn process has exited" in message:
            return True
    if isinstance(exc, OSError) and exc.errno in (errno.EBADF, errno.EIO, errno.EINVAL):
        return True
    cause = getattr(exc, "__cause__", None)
    if cause and cause is not exc:
        return _is_closed_pty_error(cause)
    return False


# Maximum seconds one cooperative background poll may spend reading the PTY.
_ASYNC_POLL_READ_TIMEOUT = 0.05


def _coerce_flag(value, default: bool) -> bool:
    # One parser for every tool argument (helpers.tool.coerce_bool); the local
    # copy used to return False for unrecognized strings instead of the default.
    from helpers.tool import coerce_bool

    return coerce_bool(value, default)


def _group_multiline_command(command: str, powershell: bool = False) -> str:
    body = command.rstrip("\n")
    if "\n" not in body:
        return body
    opener = ". {" if powershell else "{"
    return f"{opener}\n{body}\n}}"


@dataclass
class ShellWrap:
    id: int
    session: LocalInteractiveSession | SSHInteractiveSession
    running: bool


@dataclass
class State:
    ssh_enabled: bool
    shells: dict[int, ShellWrap]


# One PTY per (agent context, session). Two concurrent calls writing to the same
# shell interleave their input and each waits for the other's prompt — the turn
# then hangs with every step "running". Serialize instead.
_SESSION_LOCKS: dict[str, asyncio.Lock] = {}
_SESSION_WAIT_CAP_SECONDS = 120


def _session_lock(agent, session: int) -> asyncio.Lock:
    """Per-(context, session) lock bound to the running loop.

    ``asyncio.Lock`` binds to the loop it is first awaited on; a process-wide
    instance reused from another loop raises "attached to a different loop".
    Keying by loop identity keeps the serialization without that landmine.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    context_id = getattr(getattr(agent, "context", None), "id", "") or "ctx"
    key = f"{id(loop)}:{context_id}:{session}"
    lock = _SESSION_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SESSION_LOCKS[key] = lock
    return lock


class CodeExecution(Tool):

    async def execute(self, **kwargs) -> Response:
        from helpers.parallel_tools import get_parallel_worker_job

        job = get_parallel_worker_job(self.agent)
        try:
            session = int(self.args.get("session", 0) or 0)
        except (TypeError, ValueError):
            session = 0
        # Terminal sessions live in agent-level state (`_cet_state`) and are shared
        # by every concurrent call of one agent, so closing them when a single
        # `parallel` job finished killed the PTY under its siblings while their
        # shell still reported `running=True` — their wait loop then never ended.
        #
        # A subagent/task context has no siblings sharing that state and nothing
        # else ever closes `_cet_state`, so those contexts still tear down; that
        # avoids leaking one shell per job for the life of the process.
        ctx_type = getattr(getattr(self.agent, "context", None), "type", None)
        owns_state = ctx_type is not None and str(getattr(ctx_type, "value", ctx_type)) != "user"
        try:
            await self.agent.handle_intervention()
            async with _session_lock(self.agent, session):
                return await self._execute(job)
        finally:
            state = getattr(self, "state", None)
            if job and owns_state and state:
                for shell in list(state.shells.values()):
                    try:
                        await shell.session.close()
                    except Exception:
                        pass

    async def _execute(self, job) -> Response:
        """Body of one call; runs while this session's lock is held.

        Runners call `execute()`; this name is kept for tests that drive the body
        directly. The pause wait happens in `execute()`, outside the lock.
        """

        runtime_arg = self.args.get("runtime", "").lower().strip()
        if runtime_arg in {"terminal", "python", "nodejs"} and not isinstance(self.args.get("code"), str):
            received = type(self.args["code"]).__name__ if "code" in self.args else "missing"
            raise RepairableException(
                f"code_execution_tool requires code to be a string for runtime {runtime_arg}; received {received}"
            )
        session = int(self.args.get("session", 0))
        self.allow_running = coerce_bool(self.args.get("allow_running", False), False)
        reset = coerce_bool(self.args.get("reset", False), False) or runtime_arg == "reset"

        # Models routinely omit `runtime` while sending the command in `code`.
        # Terminal is the documented default, so run it instead of bouncing the
        # call back with a "needs runtime" error that costs a whole iteration.
        if not runtime_arg and str(self.args.get("code") or "").strip():
            runtime_arg = "terminal"

        cfg = _get_config(self.agent)

        # `background: true` is the readable alias for `wait: false`; either flag
        # starts the command on the persistent session and returns a task id.
        background = self.args.get("background")
        if background is not None:
            wait = not _coerce_flag(background, False)
        else:
            wait = _coerce_flag(self.args.get("wait"), True)
        if not wait and runtime_arg in {"terminal", "python", "nodejs"}:
            if job is not None:
                return Response(
                    message=(
                        "Error: a background command cannot be started inside a `parallel` job; "
                        "start the command sequentially or use the `task` tool."
                    ),
                    break_loop=False,
                )
            return await self.start_background_command(
                cfg, runtime_arg, session=session, reset=reset
            )

        if runtime_arg == "python":
            response = await self.execute_python_code(
                cfg, code=self.args["code"], session=session, reset=reset
            )
        elif runtime_arg == "nodejs":
            response = await self.execute_nodejs_code(
                cfg, code=self.args["code"], session=session, reset=reset
            )
        elif runtime_arg == "terminal":
            response = await self.execute_terminal_command(
                cfg, command=self.args["code"], session=session, reset=reset
            )
        elif runtime_arg == "output":
            response = await self.get_terminal_output(
                cfg, session=session, timeouts=cfg["output_timeouts"]
            )
        elif runtime_arg == "reset":
            response = await self.reset_terminal(cfg, session=session)
        elif not runtime_arg:
            # Arguments were missing or unparseable (e.g. the gateway sent the
            # arguments object as a JSON string). Do not run anything: say what
            # the call needs instead of producing an empty "unknown" step.
            response = (
                "Error: code_execution_tool needs `runtime` (terminal|python|nodejs|output) "
                "and `code`. Re-emit the call with a real arguments object — a JSON string "
                "wrapped inside the arguments is not valid here."
            )
            self.agent.context.log.log(
                type="warning", content=f"{self.agent.agent_name}: {response}"
            )
        else:
            response = self.agent.read_prompt(
                "fw.code.runtime_wrong.md", runtime=runtime_arg
            )

        if job and runtime_arg in {"terminal", "python", "nodejs"}:
            wait_deadline = time.monotonic() + _SESSION_WAIT_CAP_SECONDS
            while self.state.shells[session].running:
                job.result = response
                response = await self.get_terminal_output(
                    cfg, session=session, reset_full_output=False,
                    timeouts=cfg["output_timeouts"],
                )
                if time.monotonic() > wait_deadline:
                    response = (
                        f"{response}\n\n[terminal session {session} is still marked "
                        f"running after {_SESSION_WAIT_CAP_SECONDS}s. Use "
                        "`runtime: output` (or `reset`) to collect or drop the command "
                        "instead of waiting for it here.]"
                    )
                    break

        if not response:
            response = self.agent.read_prompt(
                "fw.code.info.md", info=self.agent.read_prompt("fw.code.no_output.md")
            )
        return Response(message=response, break_loop=False)

    def get_log_object(self):
        import uuid
        return self.agent.context.log.log(
            type="code_exe",
            heading=self.get_heading(),
            content="",
            kvps=self.args,
            id=str(uuid.uuid4()),
        )

    def get_heading(self, text: str = ""):
        if not text:
            text = (
                f"{self.name} - {self.args['runtime']}"
                if self.args.get("runtime")
                else f"{self.name} - missing arguments"
            )
        session = self.args.get("session", None)
        session_text = f"[{session}] " if session or session == 0 else ""
        return f"icon://terminal {session_text}{truncate_text_string(text, 200)}"

    async def after_execution(self, response, **kwargs):
        self.agent.hist_add_tool_result(self.name, response.message, id=self.log.id if self.log else "", **(response.additional or {}))

    async def prepare_state(self, cfg: dict, reset=False, session: int | None = None):
        self.state: State | None = self.agent.get_data("_cet_state")
        ssh_enabled = cfg["ssh_enabled"]

        # always reset state when ssh_enabled changes
        if not self.state or self.state.ssh_enabled != ssh_enabled:
            shells: dict[int, ShellWrap] = {}
        else:
            shells = self.state.shells.copy()

        # Only reset the specified session if provided
        if reset and session is not None and session in shells:
            await shells[session].session.close()
            del shells[session]
        elif reset and not session:
            # Close all sessions if full reset requested
            for s in list(shells.keys()):
                await shells[s].session.close()
            shells = {}

        # initialize local or remote interactive shell interface for session if needed
        if session is not None and session not in shells:
            cwd = await self.ensure_cwd()
            if ssh_enabled:
                ssh_pass = await _resolve_ssh_pass(cfg["ssh_pass"])
                shell = SSHInteractiveSession(
                    self.agent.context.log,
                    cfg["ssh_addr"],
                    cfg["ssh_port"],
                    cfg["ssh_user"],
                    ssh_pass,
                    cwd=cwd,
                )
            else:
                from helpers.parallel_tools import is_parallel_worker

                # Parallel workers may run on a different event loop from the
                # shared prewarm pool and must own their terminal sessions.
                shell = None if is_parallel_worker(self.agent) else await shell_pool.take_prewarmed(cwd)

            # Only a local session returned by take_prewarmed() is already connected.
            # SSH sessions are constructed above and always need connect().
            adopted = not ssh_enabled and shell is not None
            if shell is None:
                shell = LocalInteractiveSession(cwd=cwd)

            shells[session] = ShellWrap(id=session, session=shell, running=False)
            try:
                if not adopted:
                    await shell.connect()
            except BaseException:
                await shell.close()
                raise
            # Direct parallel workers own short-lived shells on their own loops.
            if ssh_enabled is False and not is_parallel_worker(self.agent):
                shell_pool.ensure_prewarm(cwd)

        self.state = State(shells=shells, ssh_enabled=ssh_enabled)
        self.agent.set_data("_cet_state", self.state)
        return self.state

    def _command_parts(self, cfg: dict, runtime_arg: str, code: str) -> tuple[str, str]:
        if runtime_arg == "python":
            escaped_code = shlex.quote(code)
            command = f"ipython -c {escaped_code}"
            prefix = "python> " + self.format_command_for_output(code) + "\n\n"
            return command, prefix
        if runtime_arg == "nodejs":
            escaped_code = shlex.quote(code)
            node_eval = files.get_abs_path("docker/run/fs/exe/node_eval.js")
            command = f"node {shlex.quote(node_eval)} {escaped_code}"
            prefix = "node> " + self.format_command_for_output(code) + "\n\n"
            return command, prefix
        prefix = (
            ("bash>" if not runtime.is_windows() or cfg["ssh_enabled"] else "PS>")
            + self.format_command_for_output(code)
            + "\n\n"
        )
        command = _group_multiline_command(
            code, powershell=runtime.is_windows() and not cfg["ssh_enabled"]
        )
        return command, prefix

    async def execute_python_code(self, cfg: dict, session: int, code: str, reset: bool = False):
        command, prefix = self._command_parts(cfg, "python", code)
        return await self.terminal_session(cfg, session, command, reset, prefix)

    async def execute_nodejs_code(self, cfg: dict, session: int, code: str, reset: bool = False):
        command, prefix = self._command_parts(cfg, "nodejs", code)
        return await self.terminal_session(cfg, session, command, reset, prefix)

    async def execute_terminal_command(
        self, cfg: dict, session: int, command: str, reset: bool = False
    ):
        command, prefix = self._command_parts(cfg, "terminal", command)
        return await self.terminal_session(cfg, session, command, reset, prefix)

    async def start_background_command(
        self, cfg: dict, runtime_arg: str, session: int = 0, reset: bool = False
    ) -> Response:
        """Start a command in the persistent session and return immediately.

        The command keeps running in the existing shell; the returned task id is
        polled later through the `task` tool (`status`/`logs`/`await`/`cancel`).
        Polling is cooperative because the PTY reader belongs to this event loop.
        """
        from helpers import task_runtime

        code = str(self.args.get("code") or "")
        if not code.strip():
            return Response(message="Error: `code` is required.", break_loop=False)

        command, prefix = self._command_parts(cfg, runtime_arg, code)
        self.state = await self.prepare_state(cfg, reset=reset, session=session)
        shell = self.state.shells.get(session)
        if shell is None:
            return Response(
                message=f"Error: terminal session {session} is unavailable.",
                break_loop=False,
            )
        if shell.running:
            return Response(
                message=(
                    f"Error: terminal session {session} is still running a command. "
                    "Await or cancel that task first."
                ),
                break_loop=False,
            )
        if shell.session.is_terminated():
            await self.prepare_state(cfg, reset=True, session=session)
            shell = self.state.shells[session]

        shell.running = True
        self._echoed_command = command
        try:
            await shell.session.send_command(command)
        except Exception as exc:  # noqa: BLE001 - reported to the model
            shell.running = False
            PrintStyle.error(str(exc))
            return Response(
                message=f"Error: failed to start background command: {exc}",
                break_loop=False,
            )

        job = task_runtime.register_task(
            self.agent.context,
            tool_name=self.name,
            args={"runtime": runtime_arg, "session": session, "code": code},
            kind="terminal",
            canceller=self._background_canceller(session, shell),
            sync_canceller=self._background_sync_canceller(session, shell),
            parent_agent=self.agent,
        )
        # Drain the PTY continuously while the main agent works. A cooperative
        # poller alone lets noisy builds fill the kernel PTY buffer and block.
        job.drain_task = asyncio.create_task(
            self._drain_background(job, cfg, session, shell, prefix),
            name=f"a0-terminal-drain-{job.id}",
        )
        log = getattr(self, "log", None)
        if log is not None:
            log.update(content=prefix + f"started background task {job.id}")
        PrintStyle(font_color="#1B4F72", bold=True).print(
            f"{self.agent.agent_name} started background task {job.id} (session {session})"
        )
        return Response(message=task_runtime.format_started(job), break_loop=False)

    def _append_output(self, job, text: str) -> None:
        if not text:
            return
        # 1 MiB rolling tail; full output still goes through task offload when
        # the command completes, this only keeps memory bounded.
        limit = 1_048_576
        current = (job.output or "") + text
        if len(current) > limit:
            current = current[-limit:]
        job.output = current
        job.preview = current[-4000:]

    async def _drain_background(self, job, cfg, session, shell, prefix):
        from helpers import task_runtime

        try:
            while True:
                current = self.state.shells.get(session) if self.state else None
                if current is not shell or shell.session is None:
                    task_runtime.finish_task(
                        job,
                        "error",
                        error="Terminal session was reset or closed while the task was running.",
                    )
                    return
                full_output, partial_output = await shell.session.read_output(
                    timeout=0.05, reset_full_output=False
                )
                # `full_output` is cumulative (read_output appends to
                # self.full_output); only the new partial may enter the task
                # buffer, or every drain tick duplicates the whole log.
                delta = self.fix_full_output(partial_output) if partial_output else ""
                self._append_output(job, delta)
                log = getattr(self, "log", None)
                if log is not None and delta:
                    log.update(
                        content=prefix + (job.output or ""),
                        heading=self.get_heading_from_output(job.output or "", 0),
                    )
                done = shell.session.is_terminated()
                if done:
                    # The shell died (non-zero exit) or was reset: that is not a
                    # successful task. Mirror the synchronous path and report the
                    # exit code instead of handing back a partial "success".
                    get_exit_code = getattr(shell.session, "get_exit_code", None)
                    exit_code = get_exit_code() if callable(get_exit_code) else None
                    self.mark_session_idle(session)
                    if log is not None:
                        log.update(
                            content=prefix + (job.output or ""),
                            heading=self.get_heading_from_output(job.output or "", 0, True),
                        )
                    if exit_code not in (None, 0):
                        # Non-zero exit is a real failure: never report "success".
                        task_runtime.finish_task(
                            job,
                            "error",
                            result=job.output,
                            error=f"Terminal shell exited with exit code {exit_code}.",
                        )
                    else:
                        # Exit code unknown/zero: the command ended normally.
                        task_runtime.finish_task(job, "success", result=job.output)
                    return
                if not done and full_output:
                    # Only the final line can be a shell prompt. Scanning the last
                    # three lines ended tasks whose *own output* printed something
                    # prompt-shaped (e.g. `cat` of a script containing `user@host$`).
                    lines = [line for line in full_output.splitlines() if line.strip()]
                    if lines:
                        line = lines[-1].strip()
                        if len(line) > 500:
                            line = line[:250] + line[-250:]
                        done = any(pat.search(line) for pat in cfg["prompt_patterns"])
                if done:
                    self.mark_session_idle(session)
                    if log is not None:
                        log.update(
                            content=prefix + (job.output or ""),
                            heading=self.get_heading_from_output(job.output or "", 0, True),
                        )
                    task_runtime.finish_task(job, "success", result=job.output)
                    return
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            task_runtime.finish_task(job, "cancelled", error="Task was cancelled.")
            raise

    def _background_canceller(self, session: int, shell: "ShellWrap"):
        async def cancel(job) -> None:
            shell.running = False
            drain = getattr(job, "drain_task", None)
            if drain is not None and not drain.done():
                drain.cancel()
            session_obj = shell.session
            if session_obj is not None:
                try:
                    await session_obj.close()
                except Exception:  # noqa: BLE001 - cancellation is best effort
                    pass
            if self.state and self.state.shells.get(session) is shell:
                self.state.shells.pop(session, None)

        return cancel

    def _background_sync_canceller(self, session: int, shell: "ShellWrap"):
        def cancel(job) -> None:
            shell.running = False
            drain = getattr(job, "drain_task", None)
            if drain is not None and not drain.done():
                drain.cancel()
            tty = getattr(shell.session, "session", None)
            killer = getattr(tty, "kill", None)
            if callable(killer):
                try:
                    killer()
                except Exception:  # noqa: BLE001 - cancellation is best effort
                    pass
            if self.state and self.state.shells.get(session) is shell:
                self.state.shells.pop(session, None)

        return cancel

    async def terminal_session(
        self, cfg: dict, session: int, command: str, reset: bool = False, prefix: str = "", timeouts: dict | None = None
    ):
        self.state = await self.prepare_state(cfg, reset=reset, session=session)

        await self.agent.handle_intervention()  # wait for intervention and handle it, if paused

        # Check if session is running and handle it
        if not self.allow_running:
            if response := await self.handle_running_session(cfg, session):
                return response

        # A strict-mode command can terminate the persistent shell itself.
        # Recreate such a session lazily before accepting the next command.
        if self.state.shells[session].session.is_terminated():
            await self.prepare_state(cfg, reset=True, session=session)

        # try again on lost connection
        for i in range(2):
            try:
                self.state.shells[session].running = True
                self._echoed_command = command
                await self.state.shells[session].session.send_command(command)

                locl = (
                    " (local)"
                    if isinstance(self.state.shells[session].session, LocalInteractiveSession)
                    else (
                        " (remote)"
                        if isinstance(self.state.shells[session].session, SSHInteractiveSession)
                        else " (unknown)"
                    )
                )

                PrintStyle(
                    background_color="white", font_color="#1B4F72", bold=True
                ).print(f"{self.agent.agent_name} code execution output{locl}")
                return await self.get_terminal_output(
                    cfg,
                    session=session,
                    prefix=prefix,
                    timeouts=(timeouts or cfg["code_exec_timeouts"]),
                )

            except Exception as e:
                if _is_closed_pty_error(e) and i == 0:
                    PrintStyle.warning(f"Terminal session {session} was closed; resetting and retrying once.")
                    await self.prepare_state(cfg, reset=True, session=session)
                    continue
                PrintStyle.error(str(e))
                raise

    def format_command_for_output(self, command: str):
        short_cmd = command[:250]
        short_cmd = " ".join(short_cmd.split())
        short_cmd = secrets.get_secrets_manager(self.agent.context).mask_values(short_cmd)
        short_cmd = truncate_text_string(short_cmd, 100)
        return f"{short_cmd}"

    async def get_terminal_output(
        self,
        cfg: dict,
        session=0,
        reset_full_output=True,
        first_output_timeout=12,
        between_output_timeout=10,
        dialog_timeout=5,
        max_exec_timeout=240,
        sleep_time=0.1,
        prefix="",
        timeouts: dict | None = None,
    ):
        self.state = await self.prepare_state(cfg, session=session)

        # Override timeouts if a dict is provided
        if timeouts:
            first_output_timeout = timeouts.get("first_output_timeout", first_output_timeout)
            between_output_timeout = timeouts.get("between_output_timeout", between_output_timeout)
            dialog_timeout = timeouts.get("dialog_timeout", dialog_timeout)
            max_exec_timeout = timeouts.get("max_exec_timeout", max_exec_timeout)

        prompt_patterns = cfg["prompt_patterns"]
        dialog_patterns = cfg["dialog_patterns"]

        start_time = time.time()
        last_output_time = start_time
        full_output = ""
        truncated_output = ""
        got_output = False

        # if prefix, log right away
        if prefix:
            self.log.update(content=prefix)

        while True:
            await asyncio.sleep(sleep_time)
            try:
                full_output, partial_output = await self.state.shells[session].session.read_output(
                    timeout=1, reset_full_output=reset_full_output
                )
            except Exception as e:
                if _is_closed_pty_error(e):
                    await self.prepare_state(cfg, reset=True, session=session)
                    self.mark_session_idle(session)
                    sysinfo = "Terminal session was closed and has been reset. Please run the command again."
                    response = self.agent.read_prompt("fw.code.info.md", info=sysinfo)
                    self.log.update(content=prefix + response)
                    return response
                raise
            reset_full_output = False  # only reset once

            await self.agent.handle_intervention()

            now = time.time()
            if partial_output:
                PrintStyle(font_color="#85C1E9").stream(partial_output)
                truncated_output = self.fix_full_output(full_output)
                await self.set_progress(truncated_output)
                heading = self.get_heading_from_output(truncated_output, 0)
                self.log.update(content=prefix + truncated_output, heading=heading)
                last_output_time = now
                got_output = True

            # ``set -e``, ``exit``, or a lost SSH channel can end the managed
            # shell without ever producing another prompt. Treat that process
            # or channel termination as a definitive command end.
            shell = self.state.shells[session].session
            if shell.is_terminated():
                exit_code = shell.get_exit_code()
                status = f" with exit code {exit_code}" if exit_code is not None else ""
                sysinfo = self.agent.read_prompt(
                    "fw.code.shell_exit.md", status=status
                )
                response = self.agent.read_prompt("fw.code.info.md", info=sysinfo)
                if truncated_output:
                    response = truncated_output + "\n\n" + response
                PrintStyle.warning(sysinfo)
                heading = self.get_heading_from_output(truncated_output, 0, True)
                self.log.update(content=prefix + response, heading=heading)
                self.mark_session_idle(session)
                return response

            if partial_output:
                # Check for shell prompt at the end of output
                last_lines = (
                    truncated_output.splitlines()[-3:] if truncated_output else []
                )
                last_lines.reverse()
                for idx, line in enumerate(last_lines):
                    line = line.strip()
                    line = line if len(line) <= 500 else line[:250] + line[-250:] # only check start and end on long lines
                    for pat in prompt_patterns:
                        if pat.search(line):
                            PrintStyle.info(
                                "Detected shell prompt, returning output early."
                            )
                            last_lines.reverse()
                            heading = self.get_heading_from_output(
                                "\n".join(last_lines), idx + 1, True
                            )
                            self.log.update(heading=heading)
                            self.mark_session_idle(session)
                            return truncated_output

            # Check for max execution time
            if now - start_time > max_exec_timeout:
                sysinfo = self.agent.read_prompt(
                    "fw.code.max_time.md", timeout=max_exec_timeout
                )
                response = self.agent.read_prompt("fw.code.info.md", info=sysinfo)
                if truncated_output:
                    response = truncated_output + "\n\n" + response
                PrintStyle.warning(sysinfo)
                heading = self.get_heading_from_output(truncated_output, 0)
                self.log.update(content=prefix + response, heading=heading)
                return response

            # Waiting for first output
            if not got_output:
                if now - start_time > first_output_timeout:
                    sysinfo = self.agent.read_prompt(
                        "fw.code.no_out_time.md",
                        timeout=round(first_output_timeout),
                        session=session,
                        command=self.format_command_for_output(self.args.get("code", "")),
                        bytes=len(full_output or ""),
                    )
                    response = self.agent.read_prompt("fw.code.status.md", info=sysinfo)
                    PrintStyle.warning(sysinfo)
                    self.log.update(content=prefix + response)
                    return response
            else:
                # Waiting for more output after first output
                if now - last_output_time > between_output_timeout:
                    sysinfo = self.agent.read_prompt(
                        "fw.code.pause_time.md",
                        timeout=round(between_output_timeout),
                        session=session,
                        command=self.format_command_for_output(self.args.get("code", "")),
                        bytes=len(full_output or ""),
                    )
                    response = self.agent.read_prompt("fw.code.status.md", info=sysinfo)
                    if truncated_output:
                        response = truncated_output + "\n\n" + response
                    PrintStyle.warning(sysinfo)
                    heading = self.get_heading_from_output(truncated_output, 0)
                    self.log.update(content=prefix + response, heading=heading)
                    return response

                # potential dialog detection
                if now - last_output_time > dialog_timeout:
                    last_lines = (
                        truncated_output.splitlines()[-2:] if truncated_output else []
                    )
                    for line in last_lines:
                        for pat in dialog_patterns:
                            if pat.search(line.strip()):
                                PrintStyle.info(
                                    "Detected dialog prompt, returning output early."
                                )

                                sysinfo = self.agent.read_prompt(
                                    "fw.code.pause_dialog.md", timeout=dialog_timeout
                                )
                                response = self.agent.read_prompt(
                                    "fw.code.info.md", info=sysinfo
                                )
                                if truncated_output:
                                    response = truncated_output + "\n\n" + response
                                PrintStyle.warning(sysinfo)
                                heading = self.get_heading_from_output(
                                    truncated_output, 0
                                )
                                self.log.update(
                                    content=prefix + response, heading=heading
                                )
                                return response

    async def handle_running_session(
        self,
        cfg: dict,
        session=0,
        reset_full_output=True,
        prefix=""
    ):
        if not self.state or session not in self.state.shells:
            return None
        if not self.state.shells[session].running:
            return None

        prompt_patterns = cfg["prompt_patterns"]
        dialog_patterns = cfg["dialog_patterns"]

        try:
            full_output, _ = await self.state.shells[session].session.read_output(
                timeout=1, reset_full_output=reset_full_output
            )
        except Exception as e:
            if _is_closed_pty_error(e):
                await self.prepare_state(cfg, reset=True, session=session)
                self.mark_session_idle(session)
                return None
            raise
        truncated_output = self.fix_full_output(full_output)
        await self.set_progress(truncated_output)
        heading = self.get_heading_from_output(truncated_output, 0)

        if self.state.shells[session].session.is_terminated():
            self.mark_session_idle(session)
            return None

        last_lines = (
            truncated_output.splitlines()[-3:] if truncated_output else []
        )
        last_lines.reverse()
        for line in last_lines:
            for pat in prompt_patterns:
                if pat.search(line.strip()):
                    PrintStyle.info(
                        "Detected shell prompt, returning output early."
                    )
                    self.mark_session_idle(session)
                    return None

        has_dialog = False
        for line in last_lines:
            for pat in dialog_patterns:
                if pat.search(line.strip()):
                    has_dialog = True
                    break
            if has_dialog:
                break

        if has_dialog:
            sys_info = self.agent.read_prompt("fw.code.pause_dialog.md", timeout=1)
        else:
            sys_info = self.agent.read_prompt(
                "fw.code.running.md",
                session=session,
                command=self.format_command_for_output(self.args.get("code", "")),
                bytes=len(truncated_output or ""),
            )

        response = self.agent.read_prompt("fw.code.status.md", info=sys_info)
        if truncated_output:
            response = truncated_output + "\n\n" + response
        PrintStyle(font_color="#FFA500", bold=True).print(response)
        self.log.update(content=prefix + response, heading=heading)
        return response

    def mark_session_idle(self, session: int = 0):
        if self.state and session in self.state.shells:
            self.state.shells[session].running = False

    async def reset_terminal(self, cfg: dict, session=0, reason: str | None = None):
        if reason:
            PrintStyle(font_color="#FFA500", bold=True).print(
                f"Resetting terminal session {session}... Reason: {reason}"
            )
        else:
            PrintStyle(font_color="#FFA500", bold=True).print(
                f"Resetting terminal session {session}..."
            )

        await self.prepare_state(cfg, reset=True, session=session)
        response = self.agent.read_prompt(
            "fw.code.info.md", info=self.agent.read_prompt("fw.code.reset.md")
        )
        self.log.update(content=response)
        return response

    def get_heading_from_output(self, output: str, skip_lines=0, done=False):
        done_icon = " icon://done_all" if done else ""

        if not output:
            return self.get_heading() + done_icon

        lines = output.splitlines()
        for i in range(len(lines) - skip_lines - 1, -1, -1):
            line = lines[i].strip()
            if not line:
                continue
            return self.get_heading(line) + done_icon

        return self.get_heading() + done_icon

    def fix_full_output(self, output: str):
        output = re.sub(r"(?<!\\)\\x[0-9A-Fa-f]{2}", "", output)
        # ConPTY re-renders the typed line on each redraw; the reader then sees
        # the command concatenated with itself. Drop those leading copies.
        echoed = getattr(self, "_echoed_command", "")
        if echoed and output.startswith(echoed):
            rest = output
            while rest.startswith(echoed):
                rest = rest[len(echoed):]
            output = rest.lstrip()
        output = truncate_text_agent(agent=self.agent, output=output, threshold=1000000)
        return output

    async def ensure_cwd(self) -> str | None:
        project_name = projects.get_context_project_name(self.agent.context)
        if project_name:
            path = projects.get_project_folder(project_name)
        else:
            set = settings.get_settings()
            path = set.get("workdir_path")

        if not path:
            return None

        if runtime.is_local_runtime():
            # bare metal: the host path is the real path, /a0/... is only a display prefix
            local = files.fix_dev_path(path)
            if runtime.is_windows() and not os.path.splitdrive(local)[0]:
                # A POSIX-style path (copied from a Linux checkout) has no drive
                # here; keep the agent inside the install's workdir instead of
                # creating C:\home\... .
                local = files.get_abs_path("usr", "workdir")
            await runtime.call_development_function(make_dir, local)
            return local

        normalized = files.normalize_a0_path(path)
        await runtime.call_development_function(make_dir, normalized)
        return normalized


# ------------------------------------------------------------------
# Internal
# ------------------------------------------------------------------

def _resolve_ssh_enabled(raw_value) -> bool:
    val = str(raw_value).strip().lower()
    if val == "auto":
        # dockerized: shell lives in the container (local TTY)
        # bare metal + local runtime: shell lives on the host (local TTY)
        # bare metal without local runtime: SSH into the Dockerized counterpart (dev setup)
        return not runtime.is_dockerized() and not runtime.is_local_runtime()
    return val in ("true", "1", "yes", "on")


def _resolve_ssh_addr(cfg_addr: str) -> str:
    if cfg_addr:
        return cfg_addr
    set = settings.get_settings()
    host = set.get("rfc_url", "localhost")
    if "//" in host:
        host = host.split("//")[1]
    if ":" in host:
        host = host.split(":")[0]
    if host.endswith("/"):
        host = host.rstrip("/")
    return host or "localhost"


async def _resolve_ssh_pass(cfg_pass: str) -> str:
    if cfg_pass:
        return cfg_pass
    return await rfc_exchange.get_root_password()


def _parse_patterns(raw, flags=0) -> list[re.Pattern]:
    lines = [str(p) for p in raw] if isinstance(raw, list) else str(raw).splitlines()
    return [re.compile(p.strip(), flags) for p in lines if p.strip()]


_TIMEOUT_KEYS = ("first_output_timeout", "between_output_timeout", "max_exec_timeout", "dialog_timeout")


def _parse_timeouts(cfg: dict, prefix: str, defaults: tuple[int, ...]) -> dict:
    return {
        key: int(cfg.get(f"{prefix}_{key}", default))
        for key, default in zip(_TIMEOUT_KEYS, defaults)
    }


def _get_config(agent) -> dict:
    cfg = plugins.get_plugin_config("_code_execution", agent=agent) or {}

    return {
        "ssh_enabled": _resolve_ssh_enabled(cfg.get("ssh_enabled", "auto")),
        "ssh_addr": _resolve_ssh_addr(str(cfg.get("ssh_addr", ""))),
        "ssh_port": int(cfg.get("ssh_port", 55022)),
        "ssh_user": str(cfg.get("ssh_user", "root")),
        "ssh_pass": str(cfg.get("ssh_pass", "")),
        "code_exec_timeouts": _parse_timeouts(cfg, "code_exec", (12, 10, 240, 5)),
        "output_timeouts": _parse_timeouts(cfg, "output", (120, 60, 600, 5)),
        "prompt_patterns": _parse_patterns(cfg.get("prompt_patterns", "")),
        "dialog_patterns": _parse_patterns(cfg.get("dialog_patterns", ""), re.IGNORECASE),
    }


def make_dir(path: str):
    import os
    os.makedirs(path, exist_ok=True)

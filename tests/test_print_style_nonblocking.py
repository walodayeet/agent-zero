"""Logging must be cheap and must survive a full non-blocking stdout.

Two independent defects, both measured on this install:

1. ``StandardOutput=journal`` gives the service a non-blocking socket, so a burst
   of output raises ``BlockingIOError`` and kills whatever task was merely
   logging. Writes now go through ``_emit_stdout``, which never sleeps in the
   event loop, drops chatty lines under back-pressure, and always attempts
   error/warning lines.

2. ``PrintStyle._get_secrets_manager`` built a fresh ``SecretsManager`` on every
   call in the bootstrap path (no agent module loaded), re-parsing the whole
   secrets file per log line: 3.555 ms/line, 83x slower than the cached 0.043 ms.
   The manager is now cached per process.
"""

from __future__ import annotations

import errno
import os
import socket
import sys
import time

import pytest

from helpers import print_style


class _NonBlockingStdout:
    def __init__(self, fileno: int) -> None:
        self._fileno = fileno

    def fileno(self) -> int:
        return self._fileno


@pytest.fixture()
def saturated_socket():
    write_end, read_end = socket.socketpair()
    write_end.setblocking(False)
    filler = b"x" * 65536
    while True:
        try:
            write_end.send(filler)
        except BlockingIOError:
            break
    try:
        yield write_end
    finally:
        write_end.close()
        read_end.close()


def test_failure_mode_is_real(saturated_socket):
    """Guard the guard: a large write to that socket really does EAGAIN."""
    with pytest.raises(BlockingIOError):
        saturated_socket.send(b"y" * 65536)


def test_print_never_raises_on_full_nonblocking_stdout(
    saturated_socket, monkeypatch
):
    monkeypatch.setattr(sys, "stdout", _NonBlockingStdout(saturated_socket.fileno()))
    monkeypatch.setattr(print_style, "_suppress_until", 0.0)

    print_style.PrintStyle().print("plain")
    print_style.PrintStyle().stream("fragment")
    print_style.PrintStyle(font_color="red", padding=True).error("critical")
    print_style.PrintStyle(font_color="#FFA500", padding=True).warning("careful")


def test_error_and_warning_bypass_suppression(saturated_socket, monkeypatch):
    monkeypatch.setattr(sys, "stdout", _NonBlockingStdout(saturated_socket.fileno()))
    monkeypatch.setattr(print_style, "_suppress_until", float("inf"))

    attempted: list[bytes] = []
    monkeypatch.setattr(
        print_style.os,
        "write",
        lambda fd, data: (attempted.append(data), len(data))[-1],
    )

    print_style.PrintStyle(font_color="#808080", padding=True).debug("chatty")
    assert attempted == [], "a suppressed chatty line must not reach os.write"

    print_style.PrintStyle(font_color="red", padding=True).error("critical failure")
    assert any(b"critical failure" in a for a in attempted)

    attempted.clear()
    print_style.PrintStyle(font_color="#FFA500", padding=True).warning("careful")
    assert any(b"careful" in a for a in attempted)


def test_saturated_burst_does_not_stall_the_loop(monkeypatch):
    monkeypatch.setattr(print_style, "_suppress_until", float("inf"))
    start = time.perf_counter()
    for i in range(100):
        print_style.PrintStyle(font_color="#808080").debug(f"line {i}")
    elapsed = time.perf_counter() - start
    assert elapsed < 0.2, f"100 suppressed lines took {elapsed:.3f}s; must not sleep"


def test_same_manager_is_reused_across_log_lines(monkeypatch):
    """A new SecretsManager per log line re-parsed the secrets file: 3.5 ms/line.

    The bootstrap path now returns the per-file-tuple singleton
    (`SecretsManager.get_instance`), so repeated `get()` calls must hit the same
    object instead of rebuilding one.
    """
    from helpers import secrets

    monkeypatch.delitem(sys.modules, "agent", raising=False)
    secrets.SecretsManager._instances.clear()

    style = print_style.PrintStyle()
    first = style._get_secrets_manager()
    second = print_style.PrintStyle()._get_secrets_manager()

    assert first is second, "the bootstrap path must reuse one manager instance"
    assert len(secrets.SecretsManager._instances) == 1


def test_secrets_cache_repairs_when_the_file_changes(tmp_path, monkeypatch):
    """A cached read must not serve stale secrets after the file changes.

    prepare.py prints before migrate_dotenv() runs, so a once-built cache never
    saw the migrated credentials and masking silently stopped covering them.
    """
    from helpers import secrets

    path = tmp_path / "secrets.env"
    path.write_text("TOKEN=first-value\n", encoding="utf-8")
    manager = secrets.SecretsManager.get_instance(str(path))
    manager.clear_cache()
    assert manager.load_secrets().get("TOKEN") == "first-value"

    path.write_text("TOKEN=second-value\n", encoding="utf-8")
    assert manager.load_secrets().get("TOKEN") == "second-value", (
        "the secrets cache must validate against the file and reload"
    )


def test_print_style_never_raises_on_full_nonblocking_stdout(full_nonblocking_stdout, monkeypatch):
    monkeypatch.setattr(print_style, "_suppress_until", 0.0)

    # Every public write path, including the padding branch that kept its own
    # bare print() and was the last one still able to escape.
    print_style.PrintStyle().print("plain")
    print_style.PrintStyle().stream("fragment")
    print_style.PrintStyle(font_color="red").warning("warn")
    print_style.PrintStyle(font_color="#808080", padding=True).debug("dbg")


def test_no_real_descriptor_still_writes_through(capsys):
    """Capture harnesses (pytest capsys, StringIO) have no kernel fd.

    `fileno()` raising must not silently discard output: captured output has to
    stay intact, otherwise every `capsys`-based test in the suite sees nothing.
    """
    print_style.PrintStyle().print("captured line")

    assert "captured line" in capsys.readouterr().out


def test_saturated_debug_burst_returns_in_milliseconds(monkeypatch):
    """N suppressed lines must not cost N x sleep: the loop must not stall."""
    import time as _time

    monkeypatch.setattr(print_style, "_suppress_until", float("inf"))
    start = _time.perf_counter()
    for i in range(100):
        print_style.PrintStyle(font_color="#808080").debug(f"line {i}")
    elapsed = _time.perf_counter() - start

    assert elapsed < 0.2, f"100 suppressed lines took {elapsed:.3f}s; must not sleep"


def test_posix_pipe_still_uses_os_write(monkeypatch):
    """The non-blocking journald socket path must keep exact byte accounting."""
    class _Pipe:
        def fileno(self):
            return 9

        def isatty(self):
            return False

        def write(self, text):
            raise AssertionError("must not use the buffered writer on a pipe")

    sent = []
    monkeypatch.setattr(print_style.sys, "stdout", _Pipe())
    monkeypatch.setattr(print_style.os, "name", "posix")
    monkeypatch.setattr(
        print_style.os, "write", lambda fd, data: sent.append(data) or len(data)
    )

    assert print_style._emit_stdout("plain", "\n", True) is True
    assert sent == [b"plain\n"]


def test_the_failure_mode_is_real(saturated_socket):
    """Guard the guard: a large write to that socket really does EAGAIN."""
    with pytest.raises(BlockingIOError):
        saturated_socket.send(b"y" * 65536)


def test_eagain_suppresses_further_writes_without_sleeping(monkeypatch):
    """After one EAGAIN, later lines must not even attempt a syscall."""
    monkeypatch.setattr(print_style, "_suppress_until", 0.0)
    monkeypatch.setattr(print_style.sys, "stdout", _NonBlockingStdout(9))
    calls = []
    monkeypatch.setattr(
        print_style.os,
        "write",
        lambda fd, data: (
            calls.append(1),
            (_ for _ in ()).throw(BlockingIOError(errno.EAGAIN, "full")),
        )[-1],
    )

    assert print_style._emit_stdout("first", "\n", True) is False
    assert len(calls) == 1, "one failing write marks the window"
    assert print_style._emit_stdout("second", "\n", True) is False
    assert len(calls) == 1, "suppressed lines must not call os.write"


def test_windows_console_uses_the_stream_not_os_write(monkeypatch):
    """On Windows stdout is io._WindowsConsoleIO (UTF-16, emoji-safe).

    `os.write` bypasses that translation, so box/emoji output would be mojibake or
    raise UnicodeEncodeError. The emitter must go through the stream object on
    Windows, and must not touch os.write at all.
    """
    written = []
    os_write_calls = []

    class _FakeWindowsConsole:
        encoding = "utf-16"

        def write(self, text):
            written.append(text)

        def flush(self):
            pass

        def fileno(self):
            return 9

        def isatty(self):
            return True

    monkeypatch.setattr(print_style.sys, "stdout", _FakeWindowsConsole())
    monkeypatch.setattr(print_style.os, "name", "nt")
    monkeypatch.setattr(
        print_style.os, "write", lambda fd, data: os_write_calls.append(data) or len(data)
    )

    assert print_style._emit_stdout("┌─ box ┐ 😀", "\n", True) is True
    assert "".join(written) == "┌─ box ┐ 😀\n", "text must reach the stream unencoded"
    assert os_write_calls == [], "must not bypass the console object"


def test_emit_stdout_drops_instead_of_raising(monkeypatch):
    """Nothing escapes when the buffer is full: the line is dropped.

    Fail-fast on purpose: this runs inside the event loop, so it must not sleep
    and retry. One EAGAIN suppresses further writes for a short window.
    """
    before = print_style._dropped_writes
    monkeypatch.setattr(print_style, "_suppress_until", 0.0)
    monkeypatch.setattr(print_style.sys, "stdout", _NonBlockingStdout(9))
    monkeypatch.setattr(
        print_style.os,
        "write",
        lambda fd, data: (_ for _ in ()).throw(BlockingIOError(errno.EAGAIN, "full")),
    )

    assert print_style._emit_stdout("dropped line", "\n", True) is False
    assert print_style._dropped_writes == before + 1


def test_emit_stdout_writes_exact_text_when_drained(monkeypatch):
    """No duplication: a retried buffered print() used to re-emit stale bytes."""
    write_end, read_end = socket.socketpair()
    write_end.setblocking(False)
    monkeypatch.setattr(sys, "stdout", _NonBlockingStdout(write_end.fileno()))
    try:
        assert print_style._emit_stdout("alpha", "\n", True) is True
        assert print_style._emit_stdout("beta", "", True) is True
        assert read_end.recv(65536) == b"alpha\nbeta"
    finally:
        write_end.close()
        read_end.close()


@pytest.fixture()
def full_nonblocking_stdout(saturated_socket, monkeypatch):
    monkeypatch.setattr(sys, "stdout", _NonBlockingStdout(saturated_socket.fileno()))
    return saturated_socket

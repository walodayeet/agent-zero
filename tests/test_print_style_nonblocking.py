"""Logging must survive a full non-blocking stdout.

systemd runs the service with `StandardOutput=journal`, which hands it a
*non-blocking* unix socket. Under output pressure (A0_WS_DEBUG + dev mode log a
line per state push) the buffer fills and a bare `print()` raises
BlockingIOError(EAGAIN) -- observed killing the task that was merely logging,
including the state push that reported turn progress.

`PrintStyle` now writes via `os.write` with a short retry budget and drops the
line rather than raising, so diagnostics can never take down real work.
"""

import errno
import os
import socket
import sys

import pytest

from helpers import print_style


class _NonBlockingStdout:
    """Minimal sys.stdout stand-in whose fd is a saturated non-blocking socket."""

    def __init__(self, fileno):
        self._fileno = fileno

    def fileno(self):
        return self._fileno

    def isatty(self):
        return False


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


@pytest.fixture()
def full_nonblocking_stdout(saturated_socket, monkeypatch):
    monkeypatch.setattr(sys, "stdout", _NonBlockingStdout(saturated_socket.fileno()))
    return saturated_socket


def test_the_failure_mode_is_real(saturated_socket):
    """Guard the guard: a large write to that socket really does EAGAIN."""
    with pytest.raises(BlockingIOError):
        saturated_socket.send(b"y" * 65536)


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


def test_print_style_never_raises_on_full_nonblocking_stdout(full_nonblocking_stdout, monkeypatch):
    monkeypatch.setattr(print_style, "_suppress_until", 0.0)

    # Every public write path, including the padding branch that kept its own
    # bare print() and was the last one still able to escape.
    print_style.PrintStyle().print("plain")
    print_style.PrintStyle().stream("fragment")
    print_style.PrintStyle(font_color="red").warning("warn")
    print_style.PrintStyle(font_color="#808080", padding=True).debug("dbg")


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


def test_no_real_descriptor_still_writes_through(capsys):
    """Capture harnesses (pytest capsys, StringIO) have no kernel fd.

    `fileno()` raising must not silently discard output: captured output has to
    stay intact, otherwise every `capsys`-based test in the suite sees nothing.
    """
    print_style.PrintStyle().print("captured line")

    assert "captured line" in capsys.readouterr().out


def test_error_and_warning_bypass_suppression(saturated_socket, monkeypatch):
    """A suppression window must never silence the line that explains a fault.

    Uses a real non-blocking fd (not capsys, which has no descriptor and takes the
    always-write path): a suppressed line must not call os.write at all, while an
    error line must still be attempted.
    """
    monkeypatch.setattr(print_style.sys, "stdout", _NonBlockingStdout(saturated_socket.fileno()))
    monkeypatch.setattr(print_style, "_suppress_until", float("inf"))

    attempted = []
    monkeypatch.setattr(
        print_style.os,
        "write",
        lambda fd, data: (attempted.append(data), len(data))[-1],
    )

    print_style.PrintStyle(font_color="#808080", padding=True).debug("chatty line")
    assert attempted == [], "suppressed line must not reach os.write"

    print_style.PrintStyle(font_color="red", padding=True).error("critical failure")
    assert any(b"critical failure" in a for a in attempted), "error must still be written"

    attempted.clear()
    print_style.PrintStyle(font_color="#FFA500", padding=True).warning("careful")
    assert any(b"careful" in a for a in attempted), "warning must still be written"


def test_saturated_debug_burst_returns_in_milliseconds(monkeypatch):
    """N suppressed lines must not cost N x sleep: the loop must not stall."""
    import time as _time

    monkeypatch.setattr(print_style, "_suppress_until", float("inf"))
    start = _time.perf_counter()
    for i in range(100):
        print_style.PrintStyle(font_color="#808080").debug(f"line {i}")
    elapsed = _time.perf_counter() - start

    assert elapsed < 0.2, f"100 suppressed lines took {elapsed:.3f}s; must not sleep"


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

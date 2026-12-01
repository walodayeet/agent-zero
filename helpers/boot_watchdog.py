"""Self-heal a boot that never finishes.

A restart can stall inside lifespan startup — a lock held by a half-shut-down
predecessor, a migration waiting on a database, an HTTP warm-up with no timeout.
The process then stays alive, never binds the port, and nothing restarts it:
systemd's ``Restart=on-failure`` only fires on exit, so the symptom is
"service active, port dead" until someone notices.

Arm this before the server starts. If the port is not accepting connections
within the budget, every thread's stack is written to the journal (so the stall
is diagnosable after the fact) and the process exits non-zero, letting
``Restart=on-failure`` bring up a clean instance.

Budget: ``A0_BOOT_STALL_SECONDS`` (default 180; ``0`` disables).
"""

import faulthandler
import os
import socket
import sys
import threading
import time

EXIT_CODE = 70
DEFAULT_SECONDS = 180.0


def _port_accepts(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def _dump_and_exit(host: str, port: int, elapsed: float) -> None:
    try:
        sys.stderr.write(
            f"\n[boot watchdog] {host}:{port} not accepting connections after "
            f"{elapsed:.0f}s — dumping thread stacks and exiting {EXIT_CODE} so "
            f"systemd can restart a clean process.\n"
        )
        sys.stderr.flush()
    except Exception:
        pass
    try:
        faulthandler.dump_traceback(all_threads=True)
    except Exception:
        pass
    try:
        sys.stderr.flush()
        sys.stdout.flush()
    except Exception:
        pass
    os._exit(EXIT_CODE)


def arm(
    port: int,
    *,
    host: str = "127.0.0.1",
    seconds: float | None = None,
    interval: float = 2.0,
    on_timeout=None,
) -> threading.Thread | None:
    """Start a daemon thread that kills the process if the port never opens.

    Returns the thread (so callers/tests can observe it) or ``None`` when the
    watchdog is disabled.
    """
    if seconds is None:
        raw = os.environ.get("A0_BOOT_STALL_SECONDS", "")
        try:
            seconds = float(raw) if str(raw).strip() else DEFAULT_SECONDS
        except (TypeError, ValueError):
            seconds = DEFAULT_SECONDS
    try:
        budget = float(seconds)
    except (TypeError, ValueError):
        budget = DEFAULT_SECONDS
    if budget <= 0 or not port:
        return None

    timeout_handler = on_timeout or (lambda h, p, e: _dump_and_exit(h, p, e))
    started = time.monotonic()

    def _watch() -> None:
        while True:
            if _port_accepts(host, port):
                return
            elapsed = time.monotonic() - started
            if elapsed >= budget:
                timeout_handler(host, port, elapsed)
                return
            time.sleep(min(interval, max(0.05, budget - elapsed)))

    thread = threading.Thread(target=_watch, name="a0-boot-watchdog", daemon=True)
    thread.start()
    return thread

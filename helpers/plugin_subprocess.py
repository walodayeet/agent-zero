"""Host-side runtime for plugins declared ``runtime: subprocess``.

Plugins that opt into the subprocess runtime run their extension hooks in a
child process (:mod:`helpers.plugin_worker`) instead of the main one, so a
crashing or spinning hook cannot take the agent down.

The parent owns three things:

* :func:`is_subprocess_plugin` — manifest lookup, no pid required.
* :class:`PluginWorker` — one lazily started child per plugin, JSON-lines
  request/response, timeout + single restart on crash.
* :func:`call` — the RPC boundary: capability gate, registry, dispatch.

Failures never raise into the turn; only a timeout does (the child is killed
first).
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from helpers import files
from helpers import plugin_capabilities
from helpers import plugins as plugins_helper
from helpers.plugin_worker import UNSERIALIZABLE, json_safe

__all__ = [
    "DEFAULT_TIMEOUT",
    "TIMEOUT_ENV",
    "UNSERIALIZABLE",
    "PluginWorker",
    "call",
    "capability_check",
    "get_worker",
    "is_subprocess_plugin",
    "stop_all",
]

WORKER_MODULE = "helpers.plugin_worker"
TIMEOUT_ENV = "A0_PLUGIN_SUBPROCESS_TIMEOUT"
DEFAULT_TIMEOUT = 30.0
CAPABILITY = "subprocess"

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
_REGISTRY: dict[str, "PluginWorker"] = {}
_REGISTRY_LOCK = threading.RLock()


def _default_timeout() -> float:
    raw = (os.environ.get(TIMEOUT_ENV) or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


_MANIFEST_CACHE: dict[str, tuple[float, bool]] = {}


def is_subprocess_plugin(plugin_dir: str | os.PathLike[str]) -> bool:
    """True when ``<plugin_dir>/plugin.yaml`` declares ``runtime: subprocess``.

    Discovery runs on every extension dispatch and once per plugin list build, so
    the YAML answer is cached by manifest mtime (1600 parses cost ~4.7 s cold).
    """
    manifest = Path(str(plugin_dir)) / "plugin.yaml"
    if not manifest.is_file():
        return False
    try:
        mtime = manifest.stat().st_mtime
    except OSError:
        return False
    key = str(manifest)
    hit = _MANIFEST_CACHE.get(key)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = files.read_file_yaml(str(manifest))
    except Exception:
        return False
    value = isinstance(data, dict) and isinstance(data.get("runtime"), str) and (
        str(data.get("runtime")).strip().lower() == "subprocess"
    )
    _MANIFEST_CACHE[key] = (mtime, value)
    return value


class PluginWorker:
    """One child process executing the extension hooks of one plugin."""

    def __init__(
        self,
        plugin: str,
        plugin_dir: str | os.PathLike[str],
        *,
        timeout: float | None = None,
    ) -> None:
        self.plugin = str(plugin)
        self.plugin_dir = str(Path(str(plugin_dir)).absolute())
        self._timeout = timeout
        self._proc: subprocess.Popen[str] | None = None
        self._queue: queue.Queue[str | None] | None = None
        self._reader: threading.Thread | None = None
        self._lock = threading.RLock()
        self._next_id = 0

    # ------------------------------------------------------------------ state
    @property
    def pid(self) -> int | None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return None
        return proc.pid

    @property
    def alive(self) -> bool:
        return self.pid is not None

    def _resolve_timeout(self, timeout: float | None) -> float:
        if timeout is not None:
            return float(timeout)
        if self._timeout is not None:
            return float(self._timeout)
        return _default_timeout()

    # ------------------------------------------------------------- lifecycle
    def start(self) -> "PluginWorker":
        """Start the child if it is not running (idempotent)."""
        with self._lock:
            if self.alive:
                return self
            self._discard()
            env = os.environ.copy()
            existing = [part for part in (env.get("PYTHONPATH") or "").split(os.pathsep) if part]
            env["PYTHONPATH"] = os.pathsep.join([_REPO_ROOT, *existing])
            self._queue = queue.Queue()
            self._proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    WORKER_MODULE,
                    "--plugin",
                    self.plugin,
                    "--root",
                    self.plugin_dir,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                cwd=_REPO_ROOT,
                env=env,
            )
            self._reader = threading.Thread(
                target=self._pump_stdout,
                args=(self._proc, self._queue),
                name=f"plugin-worker-{self.plugin}",
                daemon=True,
            )
            self._reader.start()
            return self

    @staticmethod
    def _pump_stdout(proc: subprocess.Popen[str], output: queue.Queue[str | None]) -> None:
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    output.put(line)
        except Exception:
            pass
        finally:
            output.put(None)

    def _discard(self) -> None:
        proc, self._proc = self._proc, None
        self._queue = None
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    def stop(self) -> None:
        """Terminate the child, escalating to kill when it does not exit."""
        with self._lock:
            proc, self._proc = self._proc, None
            self._queue = None
            if proc is None:
                return
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass

    def _recover(self) -> None:
        """Restart once after a crash; leave the next call to retry on failure."""
        self.stop()
        try:
            self.start()
        except Exception:
            self._discard()

    # ---------------------------------------------------------------- request
    def call(
        self,
        point: str,
        kwargs: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> list[Any]:
        """Execute ``point`` in the child and return its results.

        Raises :class:`TimeoutError` (after killing the child) when the hook
        does not answer in time. Any other failure is reported as a single
        result dict so callers can stay unaware of the crash.
        """
        limit = self._resolve_timeout(timeout)
        payload: dict[str, Any] = {
            "op": "execute",
            "point": str(point),
            "kwargs": {str(key): json_safe(value) for key, value in (kwargs or {}).items()},
        }
        try:
            return self._exchange(payload, limit)
        except TimeoutError:
            self.stop()
            raise
        except (EOFError, BrokenPipeError, OSError) as exc:
            error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            self._recover()
            return [{"ok": False, "error": error}]

    def _exchange(self, payload: dict[str, Any], timeout: float) -> list[Any]:
        with self._lock:
            if not self.alive:
                self.start()
            proc = self._proc
            output = self._queue
            if proc is None or proc.stdin is None or output is None:
                raise EOFError("plugin worker failed to start")

            self._next_id += 1
            request_id = self._next_id
            request = {"id": request_id, **payload}
            try:
                proc.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise EOFError(str(exc) or "worker closed stdin") from exc

            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"plugin '{self.plugin}' exceeded {timeout:.2f}s at "
                        f"'{payload.get('point')}'"
                    )
                try:
                    line = output.get(timeout=remaining)
                except queue.Empty:
                    raise TimeoutError(
                        f"plugin '{self.plugin}' exceeded {timeout:.2f}s at "
                        f"'{payload.get('point')}'"
                    ) from None
                if line is None:
                    raise EOFError("plugin worker exited")
                line = line.strip()
                if not line:
                    continue
                try:
                    response = json.loads(line)
                except ValueError:
                    continue  # stray non-protocol output, never trusted
                if not isinstance(response, dict) or response.get("id") != request_id:
                    continue
                if not response.get("ok"):
                    return [{"ok": False, "error": str(response.get("error") or "worker error")}]
                results = response.get("results")
                return list(results) if isinstance(results, list) else []


def _plugin_dir(plugin: str) -> str:
    return plugins_helper.find_plugin_dir(plugin) or ""


def get_worker(plugin: str, plugin_dir: str | os.PathLike[str] | None = None) -> "PluginWorker":
    """Return the registered worker for *plugin*, creating the entry if needed."""
    directory = str(Path(str(plugin_dir)).absolute()) if plugin_dir else _plugin_dir(plugin)
    if not directory:
        raise ValueError(f"plugin '{plugin}' has no directory")
    with _REGISTRY_LOCK:
        worker = _REGISTRY.get(plugin)
        if worker is not None:
            if worker.plugin_dir == directory:
                return worker
            worker.stop()
        worker = PluginWorker(plugin, directory)
        _REGISTRY[plugin] = worker
        return worker


def stop_all() -> None:
    """Stop and forget every registered worker."""
    with _REGISTRY_LOCK:
        workers = list(_REGISTRY.values())
        _REGISTRY.clear()
    for worker in workers:
        try:
            worker.stop()
        except Exception:
            pass


def capability_check(plugin: str, capability: str) -> bool:
    """Capability decision at the RPC boundary (denials never raise here)."""
    try:
        return bool(
            plugin_capabilities.require(capability, target=CAPABILITY, plugin=plugin)
        )
    except plugin_capabilities.PluginCapabilityDenied:
        return False


def call(
    plugin: str,
    point: str,
    kwargs: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> list[Any]:
    """Run a subprocess plugin's extension point through its worker."""
    directory = _plugin_dir(plugin)
    if not directory:
        return [{"ok": False, "error": f"plugin '{plugin}' not found"}]
    if not is_subprocess_plugin(directory):
        return [{"ok": False, "error": f"plugin '{plugin}' is not a subprocess plugin"}]
    if plugin_capabilities.mode() == "enforce" and not capability_check(plugin, CAPABILITY):
        return [
            {"ok": False, "error": f"plugin '{plugin}' lacks capability '{CAPABILITY}'"}
        ]
    return get_worker(plugin, directory).call(point, kwargs, timeout=timeout)

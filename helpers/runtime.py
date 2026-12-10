import argparse
from urllib.parse import urlsplit, urlunsplit
import inspect
import os

# onnxruntime and the faiss/sklearn stack each ship an OpenMP runtime; Intel's
# guard aborts the process on the duplicate. Launchers exported this, but direct
# `python run_ui.py`/systemd/harness runs need the same protection.
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
import secrets
import subprocess
from pathlib import Path
from typing import TypeVar, Callable, Awaitable, Union, overload, cast
from helpers import dotenv, rfc, files
import asyncio
import threading
import queue
import sys
import nest_asyncio

nest_asyncio.apply()

T = TypeVar("T")
R = TypeVar("R")

parser = argparse.ArgumentParser()
args = {}
dockerman = None
runtime_id = None


def initialize():
    global args
    if args:
        return
    parser.add_argument("--port", type=int, default=None, help="Web UI port")
    parser.add_argument("--host", type=str, default=None, help="Web UI host")
    parser.add_argument(
        "--cloudflare_tunnel",
        type=bool,
        default=False,
        help="Use Cloudflare Tunnel for public URL",
    )
    parser.add_argument(
        "--development", type=bool, default=False, help="Development mode"
    )

    known, unknown = parser.parse_known_args()
    args = vars(known)
    for arg in unknown:
        if "=" in arg:
            key, value = arg.split("=", 1)
            key = key.lstrip("-")
            args[key] = value

    ensure_loopback_no_proxy()
    if is_local_runtime():
        # Keep direct launches consistent with run-baremetal.sh.
        os.environ.setdefault("A0_EMBEDDING_BACKEND", "onnx")
        os.environ.setdefault("A0_PRELOAD_WAIT", "0")


def get_arg(name: str):
    global args
    return args.get(name, None)


def has_arg(name: str):
    global args
    return name in args


def is_dockerized() -> bool:
    return bool(get_arg("dockerized"))


def set_root_password(password: str):
    if not is_dockerized():
        raise Exception("root password can only be set in dockerized environments")
    subprocess.run(
        ["chpasswd"],
        input=f"root:{password}".encode(),
        capture_output=True,
        check=True,
    )
    dotenv.save_dotenv_value(dotenv.KEY_ROOT_PASSWORD, password)


def is_development() -> bool:
    return not is_dockerized()


def is_local_runtime() -> bool:
    """Bare-metal mode: run the framework and all execution locally (no RFC/Docker counterpart).

    Explicit opt-in via --local_runtime / A0_LOCAL_RUNTIME wins either way. Without it, a
    non-dockerized process with no RFC counterpart configured (no RFC_PASSWORD) is bare metal,
    while the documented IDE workflow (RFC password set) keeps delegating to Docker.
    """
    arg = get_arg("local_runtime")
    if arg is not None:
        return str(arg).lower().strip() in ("true", "1", "yes", "on")
    explicit = str(dotenv.get_dotenv_value("A0_LOCAL_RUNTIME", "")).lower().strip()
    if explicit:
        return explicit in ("true", "1", "yes", "on")
    return not is_dockerized() and not dotenv.get_dotenv_value(dotenv.KEY_RFC_PASSWORD, "")


def normalize_local_url(url: str) -> str:
    """Prefer IPv4 loopback for local gateways on bare metal.

    Container images and local LLM gateways commonly bind 127.0.0.1 only, while
    `localhost` may resolve to ::1 first and be refused. Explicit IPv6 literals
    are left untouched; Dockerized mode is unchanged.
    """
    if not url or not is_local_runtime():
        return url
    if str(dotenv.get_dotenv_value("A0_KEEP_LOCALHOST", "")).lower().strip() in ("1", "true", "yes", "on"):
        return url
    try:
        parsed = urlsplit(str(url))
    except Exception:
        return url
    if parsed.hostname != "localhost":
        return url
    netloc = "127.0.0.1" + (f":{parsed.port}" if parsed.port else "")
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def ensure_loopback_no_proxy() -> None:
    """Never send loopback traffic through a proxy (bare metal only)."""
    if not is_local_runtime():
        return
    for var in ("NO_PROXY", "no_proxy"):
        current = [part.strip() for part in os.environ.get(var, "").split(",") if part.strip()]
        for host in ("localhost", "127.0.0.1", "::1"):
            if host not in current:
                current.append(host)
        os.environ[var] = ",".join(current)


def get_local_url():
    if is_dockerized():
        return "host.docker.internal"
    return "127.0.0.1"


def get_runtime_id() -> str:
    global runtime_id
    if not runtime_id:
        runtime_id = secrets.token_hex(8)
    return runtime_id


def get_persistent_id() -> str:
    id = dotenv.get_dotenv_value("A0_PERSISTENT_RUNTIME_ID")
    if not id:
        id = secrets.token_hex(16)
        dotenv.save_dotenv_value("A0_PERSISTENT_RUNTIME_ID", id)
    return id


@overload
async def call_development_function(
    func: Callable[..., Awaitable[T]], *args, **kwargs
) -> T: ...


@overload
async def call_development_function(func: Callable[..., T], *args, **kwargs) -> T: ...


async def call_development_function(
    func: Union[Callable[..., T], Callable[..., Awaitable[T]]], *args, **kwargs
) -> T:
    if is_development() and not is_local_runtime():
        url = _get_rfc_url()
        password = _get_rfc_password()
        # Normalize path components to build a valid Python module path across OSes
        module_path = Path(
            files.deabsolute_path(func.__code__.co_filename)
        ).with_suffix("")
        module = ".".join(module_path.parts)  # __module__ is not reliable
        result = await rfc.call_rfc(
            url=url,
            password=password,
            module=module,
            function_name=func.__name__,
            args=list(args),
            kwargs=kwargs,
        )
        return cast(T, result)
    else:
        if inspect.iscoroutinefunction(func):
            return await func(*args, **kwargs)
        else:
            return func(*args, **kwargs)  # type: ignore


async def handle_rfc(rfc_call: rfc.RFCCall):
    return await rfc.handle_rfc(rfc_call=rfc_call, password=_get_rfc_password())


def _get_rfc_password() -> str:
    password = dotenv.get_dotenv_value(dotenv.KEY_RFC_PASSWORD)
    if not password:
        raise Exception("No RFC password, cannot handle RFC calls.")
    return password


def _get_rfc_url() -> str:
    # Delay import to avoid a circular import with helpers.settings.
    from helpers import settings
    set = settings.get_settings()
    url = set["rfc_url"]
    if not "://" in url:
        url = "http://" + url
    if url.endswith("/"):
        url = url[:-1]
    url = url + ":" + str(set["rfc_port_http"])
    url += "/api/rfc"
    return url


def call_development_function_sync(
    func: Union[Callable[..., T], Callable[..., Awaitable[T]]], *args, **kwargs
) -> T:
    # run async function in sync manner
    result_queue = queue.Queue()

    def run_in_thread():
        result = asyncio.run(call_development_function(func, *args, **kwargs))
        result_queue.put(result)

    thread = threading.Thread(target=run_in_thread)
    thread.start()
    thread.join(timeout=30)  # wait for thread with timeout

    if thread.is_alive():
        raise TimeoutError("Function call timed out after 30 seconds")

    result = result_queue.get_nowait()
    return cast(T, result)


def preload_enabled() -> bool:
    """A0_PRELOAD=0 keeps the embedding model out of startup (loaded on first use)."""
    raw = str(dotenv.get_dotenv_value("A0_PRELOAD", "")).strip().lower()
    return raw not in ("0", "false", "no", "off")


def get_preload_wait_seconds() -> float:
    """How long startup may block on the embedding warm-up.

    Defaults to the documented 10s budget for every runtime; the bare-metal
    launcher sets A0_PRELOAD_WAIT=0 so HTTP starts immediately while the warm-up
    keeps running in the background.
    """
    raw = str(dotenv.get_dotenv_value("A0_PRELOAD_WAIT", "")).strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 10.0


def get_web_ui_port():
    web_ui_port = (
        get_arg("port") or int(dotenv.get_dotenv_value("WEB_UI_PORT", 0)) or 5000
    )
    return web_ui_port


def get_tunnel_api_port():
    tunnel_api_port = (
        get_arg("tunnel_api_port")
        or int(dotenv.get_dotenv_value("TUNNEL_API_PORT", 0))
        or 55520
    )
    return tunnel_api_port


def get_platform():
    return sys.platform


def is_windows():
    return get_platform() == "win32"


def get_terminal_executable():
    if is_windows():
        # PowerShell 7 starts ~3x faster than Windows PowerShell 5.1 and supports
        # the bash-style `&&` the agent writes; use it when installed.
        import shutil

        executable = shutil.which("pwsh") or "powershell.exe"
        if executable.lower().endswith(".exe") and " " in executable:
            return f'"{executable}"'
        return executable
    else:
        import shutil

        return shutil.which("bash") or "/bin/bash"

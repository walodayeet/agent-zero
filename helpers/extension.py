import asyncio
from abc import abstractmethod
from typing import Any, Awaitable, Type, cast
from helpers import modules, files
from helpers import cache
from typing import TYPE_CHECKING
from functools import wraps
import inspect
import os

from helpers.print_style import PrintStyle

if TYPE_CHECKING:
    from agent import Agent


DEFAULT_EXTENSIONS_FOLDER = "python/extensions"
USER_EXTENSIONS_FOLDER = "usr/extensions"

_EXTENSIONS_CACHE_AREA = "extension_folder_classes(extensions)"
_CLASSES_CACHE_AREA = "extension_classes(extensions)"
_WEBUI_MANIFEST_CACHE_AREA = "webui_extension_manifest(extensions)(plugins)"
_SUBPROCESS_POINTS: dict[str, list[str]] = {}
_SUBPROCESS_PLUGINS: set[str] | None = None


def _extension_owner(cls) -> "str | None":
    """Plugin owning an extension class: by source path, then module name."""
    try:
        from helpers import plugin_capabilities

        filename = getattr(getattr(cls, "execute", None), "__code__", None)
        filename = getattr(filename, "co_filename", "") if filename else ""
        owner = plugin_capabilities.plugin_of_path(filename) if filename else None
        if owner:
            return owner
        return plugin_capabilities.plugin_of_module(cls.__module__)
    except Exception:
        return None


def invalidate_subprocess_cache() -> None:
    _SUBPROCESS_POINTS.clear()
    global _SUBPROCESS_PLUGINS
    _SUBPROCESS_PLUGINS = None


def _subprocess_plugin_names() -> list[str]:
    """Plugins with ``runtime: subprocess``, resolved once per plugin-change."""
    global _SUBPROCESS_PLUGINS
    if _SUBPROCESS_PLUGINS is not None:
        return list(_SUBPROCESS_PLUGINS)
    try:
        from helpers import plugin_subprocess, plugins as _plugins

        names = [
            name
            for name in (_plugins.get_plugins_list() or [])
            if (plugin_dir := _plugins.find_plugin_dir(name))
            and plugin_subprocess.is_subprocess_plugin(plugin_dir)
        ]
    except Exception:
        names = []
    _SUBPROCESS_PLUGINS = set(names)
    return names


def _subprocess_extension_folder(folder: str) -> bool:
    """True when the folder belongs to a plugin that runs hooks in a worker."""
    try:
        from helpers import files as _files, plugin_capabilities, plugin_subprocess, plugins as _plugins

        name = plugin_capabilities.plugin_of_path(_files.get_abs_path(folder))
        if not name:
            return False
        plugin_dir = _plugins.find_plugin_dir(name)
        return bool(plugin_dir and plugin_subprocess.is_subprocess_plugin(plugin_dir))
    except Exception:
        return False


def _subprocess_plugins_for_point(extension_point: str) -> list[str]:
    cached = _SUBPROCESS_POINTS.get(extension_point)
    if cached is not None:
        return cached
    try:
        import os as _os

        from helpers import plugins as _plugins

        names = []
        for name in _subprocess_plugin_names():
            plugin_dir = _plugins.find_plugin_dir(name)
            if plugin_dir and _os.path.isdir(
                _os.path.join(plugin_dir, "extensions", "python", extension_point)
            ):
                names.append(name)
    except Exception:
        names = []
    _SUBPROCESS_POINTS[extension_point] = names
    return names
_WEBUI_MANIFEST_SUFFIXES = {
    "html": (".html", ".htm", ".xhtml"),
    "js": (".js", ".mjs"),
}
# cache.toggle_area(_EXTENSIONS_CACHE_AREA, False)
# cache.toggle_area(_CLASSES_CACHE_AREA, False)


class _Unset:
    pass


_UNSET = _Unset()
_EXTENSIONS_LOG_COUNTS: dict[str, int] = {}


# debug - extensions call counter
def _log_extension_call(name: str):
    try:
        every = int(os.getenv("EXTENSIONS_LOG", "0"))
    except ValueError:
        return

    if every <= 0:
        return

    _EXTENSIONS_LOG_COUNTS[name] = _EXTENSIONS_LOG_COUNTS.get(name, 0) + 1
    _EXTENSIONS_LOG_COUNTS["_total"] = _EXTENSIONS_LOG_COUNTS.get("_total", 0) + 1

    if _EXTENSIONS_LOG_COUNTS["_total"] % every == 0:
        for key, count in _EXTENSIONS_LOG_COUNTS.items():
            print(f"{str(count):<6} {key}")


# decorator to enable implicit extension points in existing functions
def extensible(func):
    """Make a function emit two implicit extension points around its execution.

    The decorator derives two extension point folder paths from the wrapped
    function:

    - ``_functions/<module path>/<qualname path>/start``
    - ``_functions/<module path>/<qualname path>/end``

    Module path segments come from ``func.__module__`` split by ``.``.
    Qualname path segments come from the full nested ``func.__qualname__`` split
    by ``.``, excluding ``<locals>``.

    Example:

    - module ``helpers.something``
    - qualname ``Outer.Inner.__init__``

    becomes:

    - ``_functions/helpers/something/Outer/Inner/__init__/start``
    - ``_functions/helpers/something/Outer/Inner/__init__/end``

    When the wrapped function is called, the decorator builds a mutable ``data``
    payload and passes it to both extension points:

    - ``data["args"]``: positional args (extensions may replace/mutate)
    - ``data["kwargs"]``: keyword args (extensions may replace/mutate)
    - ``data["result"]``: initialized to an internal sentinel; extensions may set
      this to short-circuit the wrapped function
    - ``data["exception"]``: initialized to an internal sentinel; extensions may
      set this to a ``BaseException`` instance to force-raise

    Sync functions call ``call_extensions_sync``. Async functions call
    ``call_extensions_async``.

    Behavior:

    - ``start`` extensions run first and may mutate inputs or set
      ``data["result"]`` / ``data["exception"]``.
    - If ``data["result"]`` is still unset, the decorator calls the wrapped
      function using the possibly modified ``data["args"]`` / ``data["kwargs"]``.
    - ``end`` extensions run last and may rewrite ``data["result"]`` or replace /
      clear ``data["exception"]``.

    Finally, if ``data["exception"]`` contains an exception it is raised;
    otherwise ``data["result"]`` is returned.
    """

    def _get_agent(args, kwargs):
        from agent import Agent

        candidate = kwargs.get("agent")
        if isinstance(candidate, Agent) and bool(getattr(candidate, "__dict__", None)):
            return candidate

        for a in args:
            if isinstance(a, Agent) and bool(getattr(a, "__dict__", None)):
                return a

        return None

    def _prepare_inputs(args, kwargs):
        module_name = getattr(func, "__module__", "")
        qual_name = getattr(func, "__qualname__", "")
        if not module_name or not qual_name:
            return None

        module_parts = [part for part in module_name.split(".") if part]
        qual_parts = [part for part in qual_name.split(".") if part and part != "<locals>"]
        if not module_parts or not qual_parts:
            return None

        # Extension points are identifiers as well as relative paths: keep them
        # "/"-separated on every platform so consumers can match them by string.
        base_path = "/".join(["_functions", *module_parts, *qual_parts])
        start_point = f"{base_path}/start"
        end_point = f"{base_path}/end"

        agent = _get_agent(args, kwargs)

        data = {
            "args": args,
            "kwargs": kwargs,
            "result": _UNSET,
            "exception": None,
        }

        return start_point, end_point, agent, data

    def _process_result(data):
        exc = data.get("exception")
        if isinstance(exc, BaseException):
            raise exc

        return data.get("result")

    def _call_original(data):
        call_args = data.get("args")
        call_kwargs = data.get("kwargs")

        if not isinstance(call_args, tuple):
            call_args = (call_args,)
        if not isinstance(call_kwargs, dict):
            call_kwargs = {}

        try:
            data["result"] = func(*call_args, **call_kwargs)
        except Exception as e:
            data["exception"] = e
            return _UNSET

    async def _run_async(*args, **kwargs):
        prepared = _prepare_inputs(args, kwargs)
        if prepared is None:
            return await func(*args, **kwargs)

        start_point, end_point, agent, data = prepared

        # call pre-extensions
        await call_extensions_async(start_point, agent=agent, data=data)

        # call the original if pre-extensions don't return a result
        if (result := _process_result(data)) is _UNSET:
            _call_original(data)
            try:
                data["result"] = await data["result"]
            except Exception as e:
                data["exception"] = e

        # call post-extensions
        await call_extensions_async(end_point, agent=agent, data=data)

        result = _process_result(data)
        return None if result is _UNSET else result

    def _run_sync(*args, **kwargs):
        prepared = _prepare_inputs(args, kwargs)
        if prepared is None:
            return func(*args, **kwargs)

        start_point, end_point, agent, data = prepared

        # call pre-extensions
        call_extensions_sync(start_point, agent=agent, data=data)

        # call the original if pre-extensions don't return a result
        if (result := _process_result(data)) is _UNSET:
            _call_original(data)

        # call post-extensions
        call_extensions_sync(end_point, agent=agent, data=data)

        result = _process_result(data)
        return None if result is _UNSET else result

    if inspect.iscoroutinefunction(func):
        return wraps(func)(_run_async)

    return wraps(func)(_run_sync)


class Extension:

    def __init__(self, agent: "Agent|None", **kwargs):
        self.agent: "Agent|None" = agent
        self.kwargs = kwargs

    @abstractmethod
    def execute(self, **kwargs) -> None | Awaitable[None]:
        pass


async def call_extensions_async(
    extension_point: str, agent: "Agent|None" = None, **kwargs
):
    _log_extension_call(extension_point)

    # fetch classes for this extension point and agent
    classes = _get_extension_classes(extension_point, agent=agent, **kwargs)

    # execute unique extensions
    import os as _os
    _timing = _os.environ.get("A0_PROMPT_TIMING") == "1" and extension_point.startswith(
        ("message_loop_prompts", "message_loop_start", "monologue_start", "before_main_llm_call")
    )
    try:
        _timeout = float(_os.environ.get("A0_EXTENSION_TIMEOUT", "0") or 0)
    except ValueError:
        _timeout = 0.0
    from helpers import plugin_capabilities, plugin_telemetry

    # Subprocess-runtime plugins never get imported here: their folders are
    # filtered in _get_extension_classes, and dispatched once per plugin/point.
    subprocess_owners = _subprocess_plugins_for_point(extension_point)
    if subprocess_owners:
        from helpers import plugin_subprocess

    for _owner in subprocess_owners:
        _wstarted = __import__("time").perf_counter()
        try:
            results = plugin_subprocess.call(_owner, extension_point, kwargs)
            errors = [item for item in (results or []) if isinstance(item, dict) and item.get("ok") is False]
            plugin_telemetry.record(
                _owner,
                extension_point,
                __import__("time").perf_counter() - _wstarted,
                error=bool(errors),
            )
            if errors:
                PrintStyle.warning(
                    f"Plugin {_owner} at '{extension_point}' (subprocess): "
                    f"{errors[0].get('error', 'unknown error')}"
                )
        except TimeoutError:
            plugin_telemetry.record(_owner, extension_point, __import__("time").perf_counter() - _wstarted, error=True)
            PrintStyle.warning(f"Plugin {_owner} at '{extension_point}' (subprocess) timed out")
        except Exception as exc:
            plugin_telemetry.record(_owner, extension_point, __import__("time").perf_counter() - _wstarted, error=True)
            PrintStyle.warning(f"Plugin {_owner} at '{extension_point}' (subprocess) failed: {exc}")

    for cls in classes:
        _started = __import__("time").perf_counter()
        _error = False
        try:
            result = cls(agent=agent).execute(**kwargs)
            if isinstance(result, Awaitable):
                if _timeout > 0:
                    async with asyncio.timeout(_timeout):
                        await result
                else:
                    await result
        except TimeoutError:
            _error = True
            PrintStyle.warning(
                f"Extension {cls.__module__}.{cls.__name__} at '{extension_point}' "
                f"exceeded {_timeout:.1f}s and was skipped."
            )
        except Exception:
            _error = True
            raise
        finally:
            _owner = _extension_owner(cls)
            if _owner:
                plugin_telemetry.record(
                    _owner,
                    extension_point,
                    __import__("time").perf_counter() - _started,
                    error=_error,
                )
            if _timing:
                try:
                    with open(__import__("tempfile").gettempdir() + "/a0-ext-timing.log", "a") as fh:
                        fh.write(f"{__import__('time').time():.3f} {extension_point} {cls.__name__} {__import__('time').perf_counter()-_started:.3f}\n")
                except Exception:
                    pass


def call_extensions_sync(extension_point: str, agent: "Agent|None" = None, **kwargs):
    _log_extension_call(extension_point)

    # fetch classes for this extension point and agent
    classes = _get_extension_classes(extension_point, agent=agent, **kwargs)

    # execute unique extensions
    for cls in classes:
        result = cls(agent=agent).execute(**kwargs)
        if isinstance(result, Awaitable):
            raise ValueError(
                f"Extension {cls.__name__} returned awaitable in sync mode"
            )


def get_webui_extensions(
    agent: "Agent | None", extension_point: str, filters: list[str] | None = None
):
    from helpers import subagents

    entries: list[str] = []
    effective_filters = filters or ["*"]

    # search for extension folders in all agent's paths
    folders = subagents.get_paths(
        agent,
        "extensions/webui",
        extension_point,
    )

    extensions = []

    for folder in folders:
        for filter in effective_filters:
            pattern = files.get_abs_path(folder, filter)
            extensions.extend(files.find_existing_paths_by_pattern(pattern))

    for extension in extensions:
        rel_path = files.deabsolute_path(extension)
        entries.append(rel_path)

    return entries


def get_webui_extension_manifest(
    agent: "Agent | None",
) -> dict[str, dict[str, list[str]]]:
    """Return every WebUI extension URL grouped by asset type and extension point."""
    from helpers import subagents

    cache_key = cache.determine_cache_key(agent)
    cached = cache.get(_WEBUI_MANIFEST_CACHE_AREA, cache_key)
    if cached is not None:
        return cached

    manifest: dict[str, dict[str, list[str]]] = {
        asset_type: {} for asset_type in _WEBUI_MANIFEST_SUFFIXES
    }
    roots = subagents.get_paths(agent, "extensions/webui")
    for root in roots:
        relative_files = sorted(files.list_files_in_dir_recursively(root))
        for asset_type, suffixes in _WEBUI_MANIFEST_SUFFIXES.items():
            for suffix in suffixes:
                for relative_file in relative_files:
                    if not relative_file.lower().endswith(suffix):
                        continue
                    extension_point = os.path.dirname(relative_file).replace(
                        os.sep, "/"
                    )
                    if not extension_point or extension_point == ".":
                        continue
                    absolute_path = files.get_abs_path(root, relative_file)
                    relative_path = files.deabsolute_path(absolute_path).replace(
                        os.sep, "/"
                    )
                    manifest[asset_type].setdefault(extension_point, []).append(
                        "/" + relative_path.lstrip("/")
                    )

    cache.add(_WEBUI_MANIFEST_CACHE_AREA, cache_key, manifest)
    return manifest


def _get_extension_classes(
    extension_point: str, agent: "Agent|None" = None, **kwargs
) -> list[Type[Extension]]:
    from helpers import subagents

    cache_key = cache.determine_cache_key(agent, extension_point)
    cached = cache.get(_CLASSES_CACHE_AREA, cache_key)
    if cached is not None:
        return cached

    # search for extension folders in all agent's paths
    paths = subagents.get_paths(agent, "extensions/python", extension_point)

    all_exts = [
        cls
        for path in paths
        if not _subprocess_extension_folder(path)
        for cls in _get_extensions(path)
    ]

    # merge: first ocurrence of file name is the override
    unique = {}
    for cls in all_exts:
        file = _get_file_from_module(cls.__module__)
        if file not in unique:
            unique[file] = cls
    classes = sorted(
        unique.values(), key=lambda cls: _get_file_from_module(cls.__module__)
    )
    cache.add(_CLASSES_CACHE_AREA, cache_key, classes)
    return classes


def _get_file_from_module(module_name: str) -> str:
    return module_name.split(".")[-1]


def _get_extensions(folder: str):
    folder = files.get_abs_path(folder)
    cached = cache.get(_EXTENSIONS_CACHE_AREA, folder)
    if cached is not None:
        return cached

    if not files.exists(folder):
        return []

    classes = modules.load_classes_from_folder(folder, "*", Extension)
    cache.add(_EXTENSIONS_CACHE_AREA, folder, classes)
    return classes


def register_extensions_watchdogs():
    from helpers import watchdog, projects

    def extensions_changed(items: list[watchdog.WatchItem]):
        cache.clear(_EXTENSIONS_CACHE_AREA)
        cache.clear(_CLASSES_CACHE_AREA)
        cache.clear(_WEBUI_MANIFEST_CACHE_AREA)
        PrintStyle.debug("Extensions watchdog triggered:", items)

    # extensions and usr/extensions
    watchdog.add_watchdog(
        id="extensions_base",
        roots=[
            files.get_abs_path(files.EXTENSIONS_DIR),
            files.get_abs_path(files.USER_DIR, files.EXTENSIONS_DIR),
        ],
        handler=extensions_changed,
    )

    # usr/projects/**/extensions
    watchdog.add_watchdog(
        id="extensions_projects",
        roots=[projects.PROJECTS_PARENT_DIR],
        patterns=[f"*/{projects.PROJECT_META_DIR}/**/{files.EXTENSIONS_DIR}/**/*"],
        handler=extensions_changed,
    )

    # agents and usr/agents
    watchdog.add_watchdog(
        id="extensions_agents",
        roots=[
            files.get_abs_path(files.AGENTS_DIR),
            files.get_abs_path(files.USER_DIR, files.AGENTS_DIR),
        ],
        patterns=[f"*/{files.EXTENSIONS_DIR}/**/*"],
        handler=extensions_changed,
    )

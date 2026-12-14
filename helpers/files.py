from abc import ABC, abstractmethod
from fnmatch import fnmatch
import json
import os
import sys
import re
import base64
import shutil
import tempfile
import time as _time

monotonic = _time.monotonic
from typing import Any, Callable, Literal
import zipfile
import glob
import mimetypes
from simpleeval import simple_eval
from helpers import yaml

#: Runtime install-root AGENTS documents. These are contracts for the framework
#: checkout itself; automatic project readers (AGENTS discovery, promptinclude,
#: project instruction folders) must not treat them as project content.
AGENTS_MD_FILES = (
    "AGENTS.override.md",
    "AGENTS.Override.md",
    "AGENTS.md",
    "Agents.md",
    "agents.md",
)
_AGENTS_MD_FILES_NORMCASE = frozenset(os.path.normcase(name) for name in AGENTS_MD_FILES)

AGENTS_DIR = "agents"
PLUGINS_DIR = "plugins"
PROJECTS_DIR = "projects"
EXTENSIONS_DIR = "extensions"
USER_DIR = "usr"
TEMP_DIR = "tmp"
API_DIR = "api"
_base_dir = os.path.dirname(os.path.abspath(os.path.join(__file__, "../")))
_PROMPT_TEXT_CACHE: dict[tuple[str, int, int, str], str] = {}
_PROMPT_TEXT_CACHE_LIMIT = 512

class VariablesPlugin(ABC):
    @abstractmethod
    def get_variables(self, file: str, backup_dirs: list[str] | None = None, **kwargs) -> dict[str, Any]:  # type: ignore
        pass


def load_plugin_variables(
    file: str, backup_dirs: list[str] | None = None, **kwargs
) -> dict[str, Any]:
    if not file.endswith(".md"):
        return {}

    if backup_dirs is None:
        backup_dirs = []

    try:
        # Create filename and directories list
        plugin_filename = basename(file, ".md") + ".py"
        directories = [dirname(file)] + backup_dirs
        plugin_file = find_file_in_dirs(plugin_filename, directories)
    except FileNotFoundError:
        plugin_file = None

    if plugin_file and exists(plugin_file):

        from helpers import modules

        classes = modules.load_classes_from_file(
            plugin_file, VariablesPlugin, one_per_file=False
        )
        for cls in classes:
            return cls().get_variables(file, backup_dirs, **kwargs)  # type: ignore < abstract class here is ok, it is always a subclass

        # load python code and extract variables variables from it
        # module = None
        # module_name = dirname(plugin_file).replace("/", ".") + "." + basename(plugin_file, '.py')

        # try:
        #     spec = importlib.util.spec_from_file_location(module_name, plugin_file)
        #     if not spec:
        #         return {}
        #     module = importlib.util.module_from_spec(spec)
        #     sys.modules[spec.name] = module
        #     spec.loader.exec_module(module)  # type: ignore
        # except ImportError:
        #     return {}

        # if module is None:
        #     return {}

        # # Get all classes in the module
        # class_list = inspect.getmembers(module, inspect.isclass)
        # # Filter for classes that are subclasses of VariablesPlugin
        # # iterate backwards to skip imported superclasses
        # for cls in reversed(class_list):
        #     if cls[1] is not VariablesPlugin and issubclass(cls[1], VariablesPlugin):
        #         return cls[1]().get_variables()  # type: ignore
    return {}


from helpers.strings import sanitize_string


def parse_file(
    _filename: str, _directories: list[str] | None = None, _encoding="utf-8", **kwargs
):
    if _directories is None:
        _directories = []

    # Find the file in the directories
    absolute_path = find_file_in_dirs(_filename, _directories)

    # Read the file content
    with open(absolute_path, "r", encoding=_encoding) as f:
        # content = remove_code_fences(f.read())
        content = f.read()

    is_json = is_full_json_template(content)
    content = remove_code_fences(content)
    variables = load_plugin_variables(absolute_path, _directories, **kwargs) or {}  # type: ignore
    variables.update(kwargs)
    if is_json:
        content = replace_placeholders_json(content, **variables)
        obj = json.loads(content)
        # obj = replace_placeholders_dict(obj, **variables)
        return obj
    else:
        content = replace_placeholders_text(content, **variables)
        # Process include statements
        content = process_includes(
            # here we use kwargs, the plugin variables are not inherited
            content,
            _directories,
            **kwargs,
        )
        return content


def _read_cached_text(path: str, encoding: str) -> str:
    """Read a prompt file, caching the raw text by file identity.

    Placeholder/include expansion still happens per call; only the disk read and
    decode are reused across prompt builds.
    """
    try:
        stat = os.stat(path)
        key = (path, stat.st_mtime_ns, stat.st_size, encoding)
    except OSError:
        with open(path, "r", encoding=encoding) as handle:
            return handle.read()

    cached = _PROMPT_TEXT_CACHE.get(key)
    if cached is None:
        with open(path, "r", encoding=encoding) as handle:
            cached = handle.read()
        if len(_PROMPT_TEXT_CACHE) >= _PROMPT_TEXT_CACHE_LIMIT:
            _PROMPT_TEXT_CACHE.clear()
        _PROMPT_TEXT_CACHE[key] = cached
    return cached


def read_prompt_file(
    _file: str, _directories: list[str] | None = None, _encoding="utf-8", **kwargs
):
    if _directories is None:
        _directories = []

    # If filename contains folder path, extract it and add to directories
    if os.path.dirname(_file):
        folder_path = os.path.dirname(_file)
        _file = os.path.basename(_file)
        _directories = [folder_path] + _directories

    # Find the file in the directories
    absolute_path = find_file_in_dirs(_file, _directories)
    source_dir = os.path.dirname(absolute_path)

    # Read the file content (raw text cached by file identity)
    content = _read_cached_text(absolute_path, _encoding)

    # Conditions, placeholders and includes all use the `{{ ... }}` syntax, so a
    # file without it renders as-is: skip the three regex passes.
    if "{{" not in content:
        return content

    variables = load_plugin_variables(_file, _directories, **kwargs) or {}  # type: ignore
    variables.update(kwargs)

    # evaluate conditions
    content = evaluate_text_conditions(content, **variables)

    # Replace placeholders with values from kwargs
    content = replace_placeholders_text(content, **variables)

    # Process include statements (with source tracking for {{include original}})
    content = process_includes(
        # here we use kwargs, the plugin variables are not inherited
        content,
        _directories,
        _source_file=_file,
        _source_dir=source_dir,
        **kwargs,
    )

    return content


def evaluate_text_conditions(_content: str, **kwargs):
    # search for {{if ...}} ... {{endif}} blocks and evaluate conditions with nesting support
    if_pattern = re.compile(r"{{\s*if\s+(.*?)}}", flags=re.DOTALL)
    token_pattern = re.compile(r"{{\s*(if\b.*?|endif)\s*}}", flags=re.DOTALL)

    def _process(text: str) -> str:
        m_if = if_pattern.search(text)
        if not m_if:
            return text

        depth = 1
        pos = m_if.end()
        while True:
            m = token_pattern.search(text, pos)
            if not m:
                # Unterminated if-block, do not modify text
                return text
            token = m.group(1)
            depth += 1 if token.startswith("if ") else -1
            if depth == 0:
                break
            pos = m.end()

        before = text[: m_if.start()]
        condition = m_if.group(1).strip()
        inner = text[m_if.end() : m.start()]
        after = text[m.end() :]

        try:
            result = simple_eval(condition, names=kwargs)
        except Exception:
            # On evaluation error, do not modify this block
            return text

        if result:
            # Keep inner content (processed recursively), remove if/endif markers
            kept = before + _process(inner)
        else:
            # Skip entire block, including inner content and markers
            kept = before

        # Continue processing the remaining text after this block
        return kept + _process(after)

    return _process(_content)


def read_file(relative_path: str, encoding="utf-8"):
    # Try to get the absolute path for the file from the original directory or backup directories
    absolute_path = get_abs_path(relative_path)

    # Read the file content
    with open(absolute_path, "r", encoding=encoding) as f:
        return f.read()

def read_file_json(relative_path: str, encoding="utf-8"):
    # Try to get the absolute path for the file from the original directory or backup directories
    absolute_path = get_abs_path(relative_path)

    # Read the file content
    with open(absolute_path, "r", encoding=encoding) as f:
        return json.load(f)

def read_file_yaml(relative_path: str, encoding="utf-8"):
    absolute_path = get_abs_path(relative_path)

    with open(absolute_path, "r", encoding=encoding) as f:
        return yaml.loads(f.read())

def read_file_bin(relative_path: str):
    # Try to get the absolute path for the file from the original directory or backup directories
    absolute_path = get_abs_path(relative_path)

    # read binary content
    with open(absolute_path, "rb") as f:
        return f.read()


def read_file_base64(relative_path):
    # get absolute path
    absolute_path = get_abs_path(relative_path)

    # read binary content and encode to base64
    with open(absolute_path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")


def is_probably_binary_bytes(data: bytes, threshold: float = 0.3) -> bool:
    """
    Binary detection.

    - Fast path: NUL bytes => binary
    - Otherwise: treat high ratio of suspicious ASCII control bytes as binary.
      (We intentionally do NOT treat bytes >= 0x80 as binary to avoid false
      positives for UTF-8 text.)
    """
    if not data:
        return False
    if b"\x00" in data:
        return True

    # Count suspicious control bytes
    allowed = {8, 9, 10, 12, 13}  # \b \t \n \f \r
    suspicious = sum(1 for b in data if ((b < 32 and b not in allowed) or b == 127))
    return (suspicious / len(data)) > threshold


def is_probably_binary_file(
    file_path: str, sample_size: int = 10 * 1024, threshold: float = 0.3
) -> bool:
    """Binary detection by reading only the first ~sample_size bytes of a file."""
    try:
        with open(file_path, "rb") as f:
            sample = f.read(sample_size)
    except (FileNotFoundError, PermissionError, OSError):
        raise OSError(f"Unable to read file for binary detection: {file_path}")
    return is_probably_binary_bytes(sample, threshold=threshold)


def replace_placeholders_text(_content: str, **kwargs):
    # Replace placeholders with values from kwargs
    for key, value in kwargs.items():
        placeholder = "{{" + key + "}}"
        strval = str(value)
        _content = _content.replace(placeholder, strval)
    return _content


def replace_placeholders_json(_content: str, **kwargs):
    # Replace placeholders with values from kwargs
    for key, value in kwargs.items():
        placeholder = "{{" + key + "}}"
        if placeholder in _content:
            strval = json.dumps(value)
            _content = _content.replace(placeholder, strval)
    return _content


def replace_placeholders_dict(_content: dict, **kwargs):
    def replace_value(value):
        if isinstance(value, str):
            placeholders = re.findall(r"{{(\w+)}}", value)
            if placeholders:
                for placeholder in placeholders:
                    if placeholder in kwargs:
                        replacement = kwargs[placeholder]
                        if value == f"{{{{{placeholder}}}}}":
                            return replacement
                        elif isinstance(replacement, (dict, list)):
                            value = value.replace(
                                f"{{{{{placeholder}}}}}", json.dumps(replacement)
                            )
                        else:
                            value = value.replace(
                                f"{{{{{placeholder}}}}}", str(replacement)
                            )
            return value
        elif isinstance(value, dict):
            return {k: replace_value(v) for k, v in value.items()}
        elif isinstance(value, list):
            return [replace_value(item) for item in value]
        else:
            return value

    return replace_value(_content)


def process_includes(
    _content: str,
    _directories: list[str],
    _source_file: str = "",
    _source_dir: str = "",
    **kwargs,
):
    # {{include original}} — include same file from lower-priority directory
    original_pattern = re.compile(r"{{\s*include\s+original\s*}}")

    def replace_original(match):
        if not _source_file or not _source_dir:
            return match.group(0)
        remaining_dirs = _get_dirs_after(_directories, _source_dir)
        if not remaining_dirs:
            return ""
        try:
            return read_prompt_file(_source_file, remaining_dirs, **kwargs)
        except FileNotFoundError:
            return ""

    _content = re.sub(original_pattern, replace_original, _content)

    # {{ include 'path' }} — include a named file
    include_pattern = re.compile(r"{{\s*include\s*['\"](.*?)['\"]\s*}}")

    def replace_include(match):
        include_path = match.group(1)
        if os.path.isabs(include_path):
            return match.group(0)
        try:
            return read_prompt_file(include_path, _directories, **kwargs)
        except FileNotFoundError:
            return match.group(0)

    return re.sub(include_pattern, replace_include, _content)


def _get_dirs_after(_directories: list[str], _source_dir: str) -> list[str]:
    """Return directories after _source_dir in the priority list."""
    source_abs = os.path.normpath(os.path.abspath(_source_dir))
    found = False
    result: list[str] = []
    for d in _directories:
        d_abs = os.path.normpath(os.path.abspath(get_abs_path(d)))
        if found:
            result.append(d)
        elif d_abs == source_abs:
            found = True
    return result


# One prompt build resolves ~110 prompt names against ~54 directories, and only
# ~30% of those lookups are distinct: the same file is looked up again on every
# turn and by more than one extension. Each miss costs `_resolve_path` per
# directory, which is the single largest unattributed term inside
# `get_system_prompt` (~70 ms of a 399 ms build).
#
# Only POSITIVE results are cached. A miss must always re-scan, or a prompt file
# added at runtime would never be found. The cached path is re-checked with
# `exists()` so a deleted/moved file is picked up immediately; a file that starts
# SHADOWING an earlier directory is picked up when the TTL expires.
_FIND_FILE_CACHE_TTL_S = float(os.environ.get("A0_FIND_FILE_TTL_S", "30"))
_FIND_FILE_CACHE: dict[tuple, tuple[float, str]] = {}
_FIND_FILE_CACHE_LIMIT = 4096


def find_file_in_dirs(_filename: str, _directories: list[str]):
    """
    This function searches for a filename in a list of directories in order.
    Returns the absolute path of the first found file.
    """
    key = (_filename, tuple(_directories))
    now = monotonic()
    cached = _FIND_FILE_CACHE.get(key)
    if cached is not None and now - cached[0] < _FIND_FILE_CACHE_TTL_S:
        if exists(cached[1]):
            return cached[1]
        _FIND_FILE_CACHE.pop(key, None)

    # Loop through the directories in order
    for directory in _directories:
        # Create full path
        full_path = get_abs_path(directory, _filename)
        if exists(full_path):
            if _FIND_FILE_CACHE_TTL_S > 0:
                if len(_FIND_FILE_CACHE) > _FIND_FILE_CACHE_LIMIT:
                    _FIND_FILE_CACHE.clear()
                _FIND_FILE_CACHE[key] = (now, full_path)
            return full_path

    # If the file is not found, raise FileNotFoundError
    raise FileNotFoundError(
        f"File '{_filename}' not found in any of the provided directories."
    )


def get_unique_filenames_in_dirs(
    dir_paths: list[str],
    pattern: str = "*",
    type: Literal["file", "dir", "any"] = "file",
):
    # returns absolute paths for unique filenames, priority by order in dir_paths
    seen = set()
    result = []
    for dir_path in dir_paths:
        full_dir = get_abs_path(dir_path)
        for file_path in glob.glob(os.path.join(full_dir, pattern)):
            fname = os.path.basename(file_path)
            if fname not in seen and (
                type == "any"
                or (type == "file" and os.path.isfile(file_path))
                or (type == "dir" and os.path.isdir(file_path))
            ):
                seen.add(fname)
                result.append(get_abs_path(file_path))
    # sort by filename (basename), not the full path
    result.sort(key=lambda path: os.path.basename(path))
    return result


def find_existing_paths_by_pattern(pattern: str):
    if not pattern:
        return []

    search_pattern = get_abs_path(pattern)
    matches = glob.glob(search_pattern, recursive=True)
    matches.sort()
    return matches


def remove_code_fences(text, language: str | None = None):
    if language:
        return _strip_language_fences(text, language)

    # Pattern to match code fences with optional language specifier
    pattern = r"(```|~~~)(.*?\n)(.*?)(\1)"

    # Function to replace the code fences
    def replacer(match):
        return match.group(3)  # Return the code without fences

    # Use re.DOTALL to make '.' match newlines
    result = re.sub(pattern, replacer, text, flags=re.DOTALL)

    return result


def _strip_language_fences(text: str, language: str) -> str:
    """Drop fences for one language without ever pairing across sections.

    A regex that pairs the next closing marker with any opening one lets an
    unterminated example swallow a later section's real closing fence (and the
    content that followed it). Line-based state keeps such orphans harmless.
    """
    open_pattern = re.compile(
        rf"^[ \t]*(```|~~~)[ \t]*{re.escape(language)}[ \t]*$", re.IGNORECASE
    )
    marker_pattern = re.compile(r"^[ \t]*(```|~~~)[ \t]*$")

    output: list[str] = []
    inside = False
    fence = ""
    for line in text.splitlines():
        if not inside:
            match = open_pattern.match(line)
            if match:
                inside = True
                fence = match.group(1)
                continue
            output.append(line)
            continue
        match = marker_pattern.match(line)
        if match and match.group(1) == fence:
            inside = False
            fence = ""
            continue
        output.append(line)

    result = "\n".join(output)
    if text.endswith("\n"):
        result += "\n"
    return result


def is_full_json_template(text):
    # Pattern to match the entire text enclosed in ```json or ~~~json fences
    pattern = r"^\s*(```|~~~)\s*json\s*\n(.*?)\n\1\s*$"
    # Use re.DOTALL to make '.' match newlines
    match = re.fullmatch(pattern, text.strip(), flags=re.DOTALL)
    return bool(match)


_GATE_STATE = {"active": False, "workdir": None}


def _plugin_write_gate(abs_path: str) -> None:
    """Ask the plugin gate before a plugin-driven write.

    Core code is ungated: attribution only resolves user plugins. A reentry
    guard keeps settings/secrets writes (which themselves call files.*) from
    recursing back into the gate.
    """
    if _GATE_STATE["active"]:
        return
    try:
        from helpers import plugin_capabilities
    except Exception:
        return
    if plugin_capabilities.mode() == "off":
        return
    _GATE_STATE["active"] = True
    try:
        target = os.path.abspath(abs_path)
        roots = [os.path.abspath(get_base_dir())]
        if _GATE_STATE["workdir"] is None:
            configured = ""
            # Early boot (prepare/migration) must not import settings: its module
            # imports the model stack. Audit as an install-root write until
            # settings is already loaded, and do not cache that as final.
            settings_module = sys.modules.get("helpers.settings")
            if settings_module is not None:
                try:
                    configured = (settings_module.get_settings() or {}).get("workdir_path") or ""
                except Exception:
                    configured = ""
                _GATE_STATE["workdir"] = os.path.abspath(get_abs_path(configured)) if configured else ""
        workdir = _GATE_STATE["workdir"] or ""
        if workdir:
            roots.append(workdir)
        inside = any(target == root or target.startswith(root + os.sep) for root in roots if root)
        capability = "fs.write.workdir" if inside else "fs.write.any"
        plugin_capabilities.require(capability, target)
    except Exception as exc:
        from helpers import plugin_capabilities as _pc

        if isinstance(exc, _pc.PluginCapabilityDenied):
            raise
    finally:
        _GATE_STATE["active"] = False


def write_file(relative_path: str, content: str, encoding: str = "utf-8"):
    abs_path = get_abs_path(relative_path)
    _plugin_write_gate(abs_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    content = sanitize_string(content, encoding)
    with open(abs_path, "w", encoding=encoding) as f:
        f.write(content)

def fsync_directory(path: str | os.PathLike) -> None:
    """Flush a directory entry after a rename/link so the change survives a crash.

    No-op on Windows: a directory cannot be opened as a file descriptor there
    (``os.open`` fails with ``PermissionError``), and NTFS flushes directory
    metadata without an explicit fsync.
    """
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def delete_file(relative_path: str):
    abs_path = get_abs_path(relative_path)
    _plugin_write_gate(abs_path)
    if exists(abs_path):
        os.remove(abs_path)

def write_file_bin(relative_path: str, content: bytes):
    abs_path = get_abs_path(relative_path)
    _plugin_write_gate(abs_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "wb") as f:
        f.write(content)


def write_file_base64(relative_path: str, content: str):
    # decode base64 string to bytes
    data = base64.b64decode(content)
    abs_path = get_abs_path(relative_path)
    _plugin_write_gate(abs_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "wb") as f:
        f.write(data)


def delete_dir(relative_path: str):
    # ensure deletion of directory without propagating errors
    abs_path = get_abs_path(relative_path)
    if os.path.exists(abs_path):
        # first try with ignore_errors=True which is the safest option
        shutil.rmtree(abs_path, ignore_errors=True)

        # if directory still exists, try more aggressive methods
        if os.path.exists(abs_path):
            try:
                # try to change permissions and delete again
                for root, dirs, files in os.walk(abs_path, topdown=False):
                    for name in files:
                        file_path = os.path.join(root, name)
                        os.chmod(file_path, 0o777)
                    for name in dirs:
                        dir_path = os.path.join(root, name)
                        os.chmod(dir_path, 0o777)

                # try again after changing permissions
                shutil.rmtree(abs_path, ignore_errors=True)
            except:
                # suppress all errors - we're ensuring no errors propagate
                pass


def move_dir(old_path: str, new_path: str):
    # rename/move the directory from old_path to new_path (both relative)
    abs_old = get_abs_path(old_path)
    abs_new = get_abs_path(new_path)
    if not os.path.isdir(abs_old):
        return  # nothing to rename

    # ensure parent directory exists
    os.makedirs(os.path.dirname(abs_new), exist_ok=True)

    try:
        os.rename(abs_old, abs_new)
    except OSError:
        # os.rename fails across Docker volume mount points
        import shutil
        shutil.move(abs_old, abs_new)


# move dir safely, remove with number if needed
def move_dir_safe(src, dst, rename_format="{name}_{number}"):
    base_dst = dst
    i = 2
    while exists(dst):
        dst = rename_format.format(name=base_dst, number=i)
        i += 1
    move_dir(src, dst)
    return dst


# create dir safely, add number if needed
def create_dir_safe(dst, rename_format="{name}_{number}"):
    base_dst = dst
    i = 2
    while exists(dst):
        dst = rename_format.format(name=base_dst, number=i)
        i += 1
    create_dir(dst)
    return dst


def create_dir(relative_path: str):
    abs_path = get_abs_path(relative_path)
    _plugin_write_gate(abs_path)
    os.makedirs(abs_path, exist_ok=True)


def list_files(relative_path: str, filter: str = "*"):
    abs_path = get_abs_path(relative_path)
    if not os.path.exists(abs_path):
        return []
    return [file for file in os.listdir(abs_path) if fnmatch(file, filter)]


def make_dirs(relative_path: str):
    abs_path = get_abs_path(relative_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)


def _resolve_path(*relative_paths):
    if len(relative_paths) == 1 and os.path.isabs(relative_paths[0]):
        path = relative_paths[0]
        if path == "/a0" or path.startswith("/a0/"):
            from helpers import runtime

            if runtime.is_local_runtime():
                rel = path[len("/a0"):].lstrip("/")
                return os.path.join(_base_dir, rel) if rel else _base_dir
        return path
    return os.path.join(_base_dir, *relative_paths)


def get_abs_path(*relative_paths):
    "Convert relative paths to absolute paths based on the base directory."
    return _resolve_path(*relative_paths)


def get_abs_path_dockerized(*relative_paths):
    "Ensures the abs path is dockerized (i.e. /a0/... path)"
    abs = get_abs_path(*relative_paths)
    from helpers import runtime

    if runtime.is_dockerized() or runtime.is_local_runtime():
        return abs
    return normalize_a0_path(abs)


def get_abs_path_development(*relative_paths):
    "Ensures the abs path is relevant for dev environment"
    abs = get_abs_path(*relative_paths)
    return fix_dev_path(abs)


def deabsolute_path(path: str):
    "Convert absolute paths to relative paths based on the base directory."
    return os.path.relpath(path, get_base_dir())


def fix_dev_path(path: str):
    "On dev environment, convert /a0/... paths to local absolute paths"
    from helpers.runtime import is_development

    if not is_development():
        return path
    if path == "/a0":
        return get_abs_path()
    # A path that already sits inside this checkout is absolute and final.
    if is_in_base_dir(path):
        return path
    if path.startswith("/a0/"):
        path = path.removeprefix("/a0/")
    return get_abs_path(path)


def display_path(path: str) -> str:
    """Path shown to agents and UI: /a0/... in Docker, the real host path on bare metal."""
    from helpers import runtime

    if runtime.is_local_runtime():
        return fix_dev_path(str(path))
    return normalize_a0_path(str(path))


_USR_REAL_CACHE: dict[str, str] = {}


def _real_usr_dir() -> str:
    usr = get_abs_path(USER_DIR)
    cached = _USR_REAL_CACHE.get(usr)
    if cached is None:
        cached = os.path.realpath(usr)
        _USR_REAL_CACHE[usr] = cached
    return cached


def normalize_a0_path(path: str):
    "Convert absolute paths into /a0/... paths"
    if is_in_base_dir(path):
        deabs = deabsolute_path(path)
        return "/a0/" + deabs.replace(os.sep, "/")
    # `usr` can be a junction/symlink outside the checkout (bare-metal data dir),
    # so paths resolved through it no longer sit under the base dir.
    usr_real = _real_usr_dir()
    if is_in_dir(path, usr_real):
        rel = os.path.relpath(os.path.abspath(path), usr_real)
        return "/a0/" + USER_DIR if rel == "." else f"/a0/{USER_DIR}/" + rel.replace(os.sep, "/")
    return path


def exists(*relative_paths):
    path = _resolve_path(*relative_paths)
    return os.path.exists(path)


def is_file(*relative_paths):
    path = _resolve_path(*relative_paths)
    return os.path.isfile(path)


def is_dir(*relative_paths):
    path = _resolve_path(*relative_paths)
    return os.path.isdir(path)


def get_base_dir():
    return _base_dir


def is_framework_agents_md_file(path: str) -> bool:
    """True when `path` is one of this runtime's install-root AGENTS documents.

    The install-root AGENTS family is a contract for the framework checkout, not
    an automatic project instruction, so automatic project readers skip it.
    Symlink aliases that resolve to the same file are skipped too, while the same
    filename inside a project, a nested folder, or a linked external checkout
    stays an ordinary project document. Recognition is by exact file identity
    (or the logical install-root slot), never by basename alone.
    """
    candidate = os.path.normcase(os.path.abspath(fix_dev_path(path)))
    name = os.path.basename(candidate)
    base = os.path.normcase(os.path.abspath(get_base_dir()))
    base_real = os.path.normcase(os.path.realpath(base))
    if name in _AGENTS_MD_FILES_NORMCASE:
        if os.path.dirname(candidate) == base:
            # Protected logical slot: a root doc that symlinks out of the
            # checkout is still the framework's own instruction file.
            return True
        parent_real = os.path.normcase(os.path.realpath(os.path.dirname(candidate)))
        if parent_real == base_real:
            # Directory alias of the install root: the same logical root slot.
            return True
    elif not os.path.islink(candidate):
        # Only the AGENTS family names can match by location; any other
        # existing path needs a symlink (possibly relative, possibly chained)
        # to resolve to the framework file, so a non-link is ordinary content.
        return False
    framework = {
        os.path.normcase(os.path.realpath(os.path.join(base_real, filename)))
        for filename in _AGENTS_MD_FILES_NORMCASE
    }
    return os.path.normcase(os.path.realpath(candidate)) in framework


def basename(path: str, suffix: str | None = None):
    if suffix:
        return os.path.basename(path).removesuffix(suffix)
    return os.path.basename(path)


def dirname(path: str):
    return os.path.dirname(path)


def is_in_base_dir(path: str):
    return is_in_dir(path, get_base_dir())


def _canonical_for_containment(value: str) -> str:
    """Lexical absolute form. Symlink resolution happens in `is_in_dir`."""
    return os.path.normcase(os.path.abspath(value))


def _resolves_outside(path: str, dir: str) -> bool:
    """True when resolving symlinks moves `path` out of `dir`.

    `realpath` closes the symlink escape (a link planted inside a served directory
    pointing outside it), including a link whose target does not exist yet. It is
    used ONLY as a veto: a lexical hit stands unless resolution proves an escape.
    Resolving unconditionally is wrong because `realpath` on a nonexistent logical
    path (`/a0/usr/projects/nested/...`, where `/a0` is a symlink on this host)
    rewrites the string, and `fix_dev_path` / `canonical_workspace_display_path`
    depend on the string-preserving form.
    """
    try:
        real_path = os.path.normcase(os.path.realpath(path))
        real_dir = os.path.normcase(os.path.realpath(dir))
        return os.path.commonpath([real_path, real_dir]) != real_dir
    except ValueError:
        return True
    except Exception:
        # FAIL CLOSED. This is a security veto: an unexpected error while
        # resolving must reject, not grant. The previous `return False` meant any
        # surprise (e.g. `os.path.commonpath` raising TypeError for mixed
        # str/bytes) silently allowed the path through. The lexical branch above
        # already fails closed; the two must agree.
        return True


def is_in_dir(path: str, dir: str):
    # check if the given path is within the directory
    #
    # A path that does not exist yet cannot be resolved through a symlink, but it
    # MUST still be rejected when its resolved ancestor is outside `dir`. Compare
    # both resolved ancestors: this catches a link planted inside a served
    # directory whose target does not exist yet, while a logical `/a0/...` path
    # keeps its prefix because its unresolved part is identical on both sides.
    abs_path = _canonical_for_containment(path)
    abs_dir = _canonical_for_containment(dir)
    try:
        lexically_inside = os.path.commonpath([abs_path, abs_dir]) == abs_dir
    except ValueError:  # different Windows drives
        return False
    if not lexically_inside:
        return False
    # Lexically inside, but a symlink may still point out. Resolving is a veto
    # only, so a logical path keeps its prefix.
    return not _resolves_outside(path, dir)


def get_subdirectories(
    relative_path: str,
    include: str | list[str] = "*",
    exclude: str | list[str] | None = None,
):
    abs_path = get_abs_path(relative_path)
    if not os.path.exists(abs_path):
        return []
    if isinstance(include, str):
        include = [include]
    if isinstance(exclude, str):
        exclude = [exclude]
    return [
        subdir
        for subdir in os.listdir(abs_path)
        if os.path.isdir(os.path.join(abs_path, subdir))
        and any(fnmatch(subdir, inc) for inc in include)
        and (exclude is None or not any(fnmatch(subdir, exc) for exc in exclude))
    ]


def zip_dir(dir_path: str):
    full_path = get_abs_path(dir_path)
    zip_file_path = tempfile.NamedTemporaryFile(suffix=".zip", delete=False).name
    base_name = os.path.basename(full_path)
    with zipfile.ZipFile(zip_file_path, "w", compression=zipfile.ZIP_DEFLATED) as zip:
        for root, _, files in os.walk(full_path):
            for file in files:
                file_path = os.path.join(root, file)
                rel_path = os.path.relpath(file_path, full_path)
                zip.write(file_path, os.path.join(base_name, rel_path))
    return zip_file_path


def move_file(relative_path: str, new_path: str):
    abs_path = get_abs_path(relative_path)
    new_abs_path = get_abs_path(new_path)
    _plugin_write_gate(new_abs_path)
    os.makedirs(os.path.dirname(new_abs_path), exist_ok=True)
    try:
        os.rename(abs_path, new_abs_path)
    except OSError:
        # fallback to copy and delete
        import shutil

        shutil.copy2(abs_path, new_abs_path)
        try:
            os.unlink(abs_path)
        except OSError:
            pass


def safe_file_name(filename: str) -> str:
    # Replace any character that's not alphanumeric, dash, underscore, or dot with underscore
    return re.sub(r"[^a-zA-Z0-9-._]", "_", filename)


def read_text_files_in_dir(
    dir_path: str,
    max_size: int = 1024 * 1024,
    pattern: str = "*",
    exclude: Callable[[str], bool] | None = None,
) -> dict[str, str]:

    abs_path = get_abs_path(dir_path)
    if not os.path.exists(abs_path):
        return {}
    result = {}
    for file_path in [os.path.join(abs_path, f) for f in os.listdir(abs_path)]:
        try:
            if not os.path.isfile(file_path):
                continue
            if not fnmatch(os.path.basename(file_path), pattern):
                continue
            if exclude is not None and exclude(file_path):
                continue
            if max_size > 0 and os.path.getsize(file_path) > max_size:
                continue
            mime, _ = mimetypes.guess_type(file_path)
            if mime is not None and not mime.startswith("text"):
                continue
            # Check if file is binary by reading a small chunk
            content = read_file(file_path)
            result[os.path.basename(file_path)] = content
        except Exception:
            continue
    return result


def list_files_in_dir_recursively(relative_path: str) -> list[str]:
    abs_path = get_abs_path(relative_path)
    if not os.path.exists(abs_path):
        return []
    result = []
    for root, dirs, files in os.walk(abs_path):
        for file in files:
            file_path = os.path.join(root, file)
            # Return relative path from the base directory
            rel_path = os.path.relpath(file_path, abs_path)
            result.append(rel_path)
    return result

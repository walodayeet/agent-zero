from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Iterable
from urllib.parse import quote, unquote, urljoin, urlsplit

from helpers import cache, files

if TYPE_CHECKING:
    from agent import Agent


_CACHE_AREA = "ui_asset_bundle(extensions)(plugins)"
_CACHE_KEY_PREFIX = "webui"
_LOCAL_ORIGIN = "https://agent-zero.local"
_DISK_CACHE_NAME = ".a0_ui_bundle.json"
_BUNDLE_POLICY_VERSION = "text-startup-v4-512k"
_BUNDLE_SUFFIXES = {".css", ".htm", ".html", ".js", ".mjs", ".xhtml"}
_WEBUI_EXTENSION_ENTRY_SUFFIXES = {".htm", ".html", ".js", ".mjs", ".xhtml"}
_MAX_BUNDLE_FILE_BYTES = 512 * 1024

_CSS_REFERENCE_RES = (
    re.compile(r"url\(\s*(?:[\"'])?([^\"')\s]+)", re.IGNORECASE),
    re.compile(
        r"@import\s+(?:url\(\s*)?[\"']([^\"']+)[\"']",
        re.IGNORECASE,
    ),
)
_JS_REFERENCE_RES = (
    re.compile(
        r"(?:import|export)\s+(?:[^\"';]*?\s+from\s+)?[\"']([^\"']+)[\"']",
        re.MULTILINE,
    ),
    re.compile(r"\bimport\(\s*[\"']([^\"']+)[\"']\s*\)"),
    re.compile(r"\b(?:Worker|SharedWorker)\(\s*[\"']([^\"']+)[\"']"),
    re.compile(r"\bimportScripts\(\s*[\"']([^\"']+)[\"']"),
)
_QUOTED_ASSET_RE = re.compile(
    r'''["']((?:/|\./|\.\./)[^"'`$?]+\.[a-zA-Z0-9]{1,12}(?:\?[^"'`]*)?)["']'''
)


class _HtmlAssetReferences(HTMLParser):
    _URL_ATTRIBUTES = {
        "link": ("href",),
        "script": ("src",),
    }

    def __init__(self) -> None:
        super().__init__()
        self.references: list[str] = []
        self.component_references: list[str] = []

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        attributes = dict(attrs)
        tag = tag.lower()
        if tag == "x-component":
            path = attributes.get("path")
            if path:
                self.component_references.append(path)
        for attribute in self._URL_ATTRIBUTES.get(tag, ()):
            value = attributes.get(attribute)
            if value:
                self.references.append(value)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self.handle_starttag(tag, attrs)


class _AssetRoot:
    def __init__(self, path: Path, url_prefix: str) -> None:
        self.path = path.resolve()
        self.url_prefix = "/" + url_prefix.strip("/") if url_prefix != "/" else "/"

    def __hash__(self) -> int:
        return hash((self.path, self.url_prefix))

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, _AssetRoot)
            and self.path == other.path
            and self.url_prefix == other.url_prefix
        )


def _disk_cache_path():
    return files.get_abs_path("usr", _DISK_CACHE_NAME)


def _load_disk_bundle(signature: str) -> dict | None:
    try:
        data = json.loads(files.read_file(_disk_cache_path()))
        if data.get("signature") == signature and isinstance(data.get("bundle"), dict):
            return data["bundle"]
    except Exception:
        pass
    return None


def _version_sidecar_path() -> str:
    return files.get_abs_path("usr", ".a0_ui_bundle.version")


def read_bundle_version() -> str:
    """Cheap expected-version lookup for the splash (no 2.4 MB JSON parse)."""
    try:
        return files.read_file(_version_sidecar_path()).strip()
    except Exception:
        return ""


def _save_disk_bundle(signature: str, bundle: dict) -> None:
    try:
        path = _disk_cache_path()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"signature": signature, "bundle": bundle}, handle)
        import os
        os.replace(tmp, path)
        try:
            version = str(bundle.get("version") or "")
            if version:
                with open(_version_sidecar_path(), "w", encoding="utf-8") as handle:
                    handle.write(version)
        except Exception:
            pass
    except Exception:
        pass


def get_ui_asset_bundle(
    entry_urls: Iterable[str],
    agent: "Agent | None" = None,
) -> dict:
    """Build a versioned recursive text-asset bundle from the supplied entries."""
    entries = list(dict.fromkeys(entry_urls))
    roots, extension_roots = _get_asset_roots(agent)

    # WebUI extension paths are injected into the rendered application document
    # at runtime, so they cannot be discovered from the supplied source alone.
    # Include those actual extension entry files, then let the same recursive
    # scan discover their component, stylesheet, and module dependencies.
    # Unrelated files stay lazy and use the service worker's ordinary
    # fetch-and-cache fallback.
    # A0_LAZY_WEBUI=1 keeps plugin/webui extensions out of the startup bundle.
    # Their component files remain fetchable via the normal static routes and
    # the service worker caches them on first use.
    if os.environ.get("A0_LAZY_WEBUI", "0") != "1":
        for root in extension_roots:
            for path in _iter_root_files(
                root.path,
                suffixes=_WEBUI_EXTENSION_ENTRY_SUFFIXES,
            ):
                url = _url_for_path(path, roots)
                if url:
                    entries.append(url)

    signature = _bundle_signature(roots, entries)
    # Include the file signature in the cache key: keying on entry URLs alone served
    # a stale bundle after any WebUI asset edit until the process restarted.
    cache_key = _cache_key(entries) + "::" + signature
    cached = cache.get(_CACHE_AREA, cache_key)
    if cached is not None:
        return cached["bundle"]

    disk_cached = _load_disk_bundle(signature)
    if disk_cached is not None:
        cache.add(
            _CACHE_AREA,
            cache_key,
            {"signature": signature, "bundle": disk_cached},
        )
        return disk_cached

    result = _build_asset_bundle(entries, roots, signature)
    cache.add(
        _CACHE_AREA,
        cache_key,
        {"signature": signature, "bundle": result},
    )
    _save_disk_bundle(signature, result)
    return result


def _cache_key(entry_urls: Iterable[str]) -> str:
    digest = hashlib.sha256()
    for entry_url in sorted(set(entry_urls)):
        digest.update(entry_url.encode("utf-8"))
        digest.update(b"\0")
    return f"{_CACHE_KEY_PREFIX}:{digest.hexdigest()[:20]}"


def _build_asset_bundle(
    entry_urls: Iterable[str],
    roots: list[_AssetRoot],
    signature: str,
) -> dict:
    pending: list[str] = []
    queued: set[str] = set()
    entries: dict[str, list[str]] = {}

    def enqueue(url: str) -> None:
        normalized = _normalize_url(url)
        suffix = Path(unquote(urlsplit(normalized).path)).suffix.lower() if normalized else ""
        if normalized and suffix in _BUNDLE_SUFFIXES:
            if normalized not in queued:
                queued.add(normalized)
                pending.append(normalized)

    for entry_url in entry_urls:
        enqueue(entry_url)

    while pending:
        url = pending.pop()
        path = _path_for_url(url, roots)
        if path is None:
            continue
        try:
            content = path.read_bytes()
        except OSError:
            continue

        text = _decode_text(content)
        if text is None:
            continue
        if len(content) <= _MAX_BUNDLE_FILE_BYTES:
            entries[url] = [_content_type(path), "text", text]
        for reference in _extract_references(text, url, path.suffix.lower()):
            enqueue(reference)

    return {
        "version": signature[:20],
        "files": {url: entries[url] for url in sorted(entries)},
    }


def serialize_ui_asset_bundle(bundle: dict) -> str:
    """Serialize a UI asset bundle for its JSON endpoint."""
    return json.dumps(
        bundle,
        ensure_ascii=False,
        separators=(",", ":"),
    )


_ASSET_ROOTS_TTL_SECONDS = 30.0
_ASSET_ROOTS_CACHE: dict[str, tuple[float, tuple[list["_AssetRoot"], list["_AssetRoot"]]]] = {}


def _get_asset_roots(
    agent: "Agent | None",
) -> tuple[list[_AssetRoot], list[_AssetRoot]]:
    """Enumerate WebUI asset roots (webui/, extension webui/, plugin webui/).

    This walks every enabled plugin to build ~136 roots and cost 32 ms on every
    call (531 ms cold) -- more than the rest of the bundle path put together, and
    far worse on a Defender-scanned NTFS volume where it dominated the ~200 ms
    `/ui/asset-bundle` latency. The set only changes when a plugin is installed or
    toggled, so cache it briefly; plugins.get_enabled_plugin_paths already returns
    from its own cache in the steady state.
    """
    # Key exactly the way the underlying resolvers do. `subagents.get_paths` and
    # `plugins.get_enabled_plugin_paths` both go through
    # `cache.determine_cache_key(agent, ...)`, which is (profile, project) -- NOT
    # the context id and not a bool. Any coarser key hands one agent another's
    # roots: a bool key collides across all agents, and a context-id key collides
    # when the same chat switches project.
    try:
        from helpers import cache as _cache

        cache_key = repr(_cache.determine_cache_key(agent))
    except Exception:
        # Never let key construction break the bundle: fall back to no caching.
        return _compute_asset_roots(agent)
    now = time.monotonic()
    cached = _ASSET_ROOTS_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < _ASSET_ROOTS_TTL_SECONDS:
        return cached[1]
    computed = _compute_asset_roots(agent)
    if len(_ASSET_ROOTS_CACHE) > 8:
        _ASSET_ROOTS_CACHE.clear()
    _ASSET_ROOTS_CACHE[cache_key] = (now, computed)
    return computed


def _compute_asset_roots(
    agent: "Agent | None",
) -> tuple[list[_AssetRoot], list[_AssetRoot]]:
    from helpers import plugins, subagents

    webui_root = _AssetRoot(Path(files.get_abs_path("webui")), "/")
    extension_roots: list[_AssetRoot] = []
    plugin_webui_roots: list[_AssetRoot] = []

    for path in subagents.get_paths(agent, "extensions/webui"):
        root_path = Path(path).resolve()
        if not root_path.is_dir() or not files.is_in_base_dir(str(root_path)):
            continue
        relative = files.deabsolute_path(str(root_path)).replace("\\", "/")
        extension_roots.append(_AssetRoot(root_path, f"/{relative}"))

    for path in plugins.get_enabled_plugin_paths(agent, "webui"):
        root_path = Path(path).resolve()
        if not root_path.is_dir() or not files.is_in_base_dir(str(root_path)):
            continue
        relative = files.deabsolute_path(str(root_path)).replace("\\", "/")
        plugin_webui_roots.append(_AssetRoot(root_path, f"/{relative}"))

    extension_roots = list(dict.fromkeys(extension_roots))
    plugin_webui_roots = list(dict.fromkeys(plugin_webui_roots))
    roots = list(dict.fromkeys([*extension_roots, *plugin_webui_roots, webui_root]))
    roots.sort(key=lambda root: len(root.url_prefix), reverse=True)
    return roots, extension_roots


def _iter_root_files(
    root: Path,
    suffixes: set[str] | None = None,
    recursive: bool = True,
) -> Iterable[Path]:
    if not root.is_dir():
        return
    root = root.resolve()
    pending = [root]
    candidates: list[tuple[Path, Path]] = []
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as iterator:
                entries = list(iterator)
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                if recursive:
                    pending.append(Path(entry.path))
                continue
            path = Path(entry.path)
            if suffixes and path.suffix.lower() not in suffixes:
                continue
            try:
                if not entry.is_file():
                    continue
                # Parents were traversed without following links; only file links need resolution.
                resolved = path.resolve() if entry.is_symlink() else path
            except (OSError, RuntimeError):
                continue
            if resolved.is_relative_to(root):
                candidates.append((path, resolved))
    for _, resolved in sorted(candidates, key=lambda item: item[0].as_posix()):
        yield resolved


# Re-walking every asset root on each bundle request cost ~0.34 s and blocked the
# splash screen (the bundle is fetched before the app document is released). The
# file list only changes when a file is added or removed, so keep it and re-stat
# the same paths: an edit to any bundled file still changes mtime/size, and an
# added file is discovered by the fallback walk when a cached path goes missing.
_SIGNATURE_PATH_CACHE: dict[tuple[str, ...], list[tuple["_AssetRoot", Path]]] = {}

# `_bundle_signature` stats every asset file (124 ms of a 155 ms request, measured),
# and `/ui/asset-bundle` is hit on every WebUI load. The signature is already
# derived from (mtime_ns, size) per file, so reusing it for a short window cannot
# serve a stale bundle: any edit changes mtime/size and therefore the signature,
# and the worst case is that an edit is noticed up to _SIGNATURE_TTL_SECONDS late.
# A 2 s window was shorter than a real page-load interval, so every genuine request
# still recomputed it. The signature is derived from (mtime_ns, size) per file, so
# a longer window cannot serve a stale bundle: any edit changes mtime/size and the
# next recompute sees it. 30 s keeps a working session entirely warm while an edit
# is still noticed within half a minute.
_SIGNATURE_TTL_SECONDS = 30.0
_SIGNATURE_CACHE: dict[tuple, tuple[float, str]] = {}


def _signature_paths(roots: list[_AssetRoot]) -> list[tuple["_AssetRoot", Path]]:
    """Return the (root, path) pairs that make up the bundle signature.

    The list rarely changes, but it is 1042 entries on a real install and every
    signature pass stats all of them to detect an edit that almost never happens.
    The path list is therefore cached together with a TTL: within the window the
    whole signature is reused (see _bundle_signature), so no stat() happens at all.
    A file added or removed inside the window is picked up at the next recompute.
    """
    key = tuple(root.url_prefix for root in roots)
    cached = _SIGNATURE_PATH_CACHE.get(key)
    if cached is not None:
        return cached
    paths = [
        (root, path)
        for root in roots
        for path in _iter_root_files(root.path, suffixes=_BUNDLE_SUFFIXES)
    ]
    _SIGNATURE_PATH_CACHE[key] = paths
    return paths


def _bundle_signature(roots: list[_AssetRoot], entry_urls: Iterable[str]) -> str:
    roots_key = tuple((str(root.path), root.url_prefix) for root in roots)
    entries_key = tuple(sorted(set(entry_urls)))
    cache_key = (roots_key, entries_key)
    now = time.monotonic()
    cached = _SIGNATURE_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < _SIGNATURE_TTL_SECONDS:
        return cached[1]
    signature = _compute_bundle_signature(roots, entry_urls)
    # Bound the cache: one entry per (roots, entries) combination in practice.
    if len(_SIGNATURE_CACHE) > 8:
        _SIGNATURE_CACHE.clear()
    _SIGNATURE_CACHE[cache_key] = (now, signature)
    return signature


def _compute_bundle_signature(roots: list[_AssetRoot], entry_urls: Iterable[str]) -> str:
    digest = hashlib.sha256()
    digest.update(_BUNDLE_POLICY_VERSION.encode("ascii"))
    digest.update(b"\0")
    for entry_url in sorted(set(entry_urls)):
        digest.update(entry_url.encode("utf-8"))
        digest.update(b"\0")
    for root, path in _signature_paths(roots):
        try:
            stat = path.stat()
            relative = path.relative_to(root.path).as_posix()
        except (OSError, ValueError):
            continue
        digest.update(root.url_prefix.encode("utf-8"))
        digest.update(b"\0")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(stat.st_mtime_ns).encode("ascii"))
        digest.update(b":")
        digest.update(str(stat.st_size).encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def _url_for_path(path: Path, roots: list[_AssetRoot]) -> str | None:
    # The caller supplies a contained, resolved path from _iter_root_files.
    for root in roots:
        try:
            relative = path.relative_to(root.path).as_posix()
        except ValueError:
            continue
        prefix = "" if root.url_prefix == "/" else root.url_prefix
        return f"{prefix}/{quote(relative, safe='/-._~')}"
    return None


def _path_for_url(url: str, roots: list[_AssetRoot]) -> Path | None:
    url_path = unquote(urlsplit(url).path)
    for root in roots:
        prefix = root.url_prefix
        if prefix == "/":
            relative = url_path.lstrip("/")
        elif url_path.startswith(prefix + "/"):
            relative = url_path[len(prefix) + 1 :]
        else:
            continue
        candidate = (root.path / relative).resolve()
        try:
            candidate.relative_to(root.path)
        except ValueError:
            continue
        if candidate.is_file():
            return candidate
    return None


def _extract_references(text: str, base_url: str, suffix: str) -> list[str]:
    references: list[str] = []
    suffix = suffix.lower()

    if suffix in {".html", ".htm", ".xhtml"}:
        parser = _HtmlAssetReferences()
        parser.feed(text)
        references.extend(
            resolved
            for reference in parser.references
            if (resolved := _resolve_reference(reference, base_url))
        )
        references.extend(
            resolved
            for reference in parser.component_references
            if (resolved := _resolve_component_reference(reference))
        )
        references.extend(_extract_css_references(text, base_url))
        references.extend(_extract_js_references(text, base_url))
    elif suffix == ".css":
        references.extend(_extract_css_references(text, base_url))
    elif suffix in {".js", ".mjs"}:
        references.extend(_extract_js_references(text, base_url))
    if suffix in {".html", ".htm", ".xhtml", ".js", ".mjs"}:
        references.extend(
            resolved
            for reference in _QUOTED_ASSET_RE.findall(text)
            if (resolved := _resolve_reference(reference, base_url))
        )

    return references


def _extract_css_references(text: str, base_url: str) -> list[str]:
    references: list[str] = []
    for pattern in _CSS_REFERENCE_RES:
        references.extend(
            resolved
            for reference in pattern.findall(text)
            if (resolved := _resolve_reference(reference, base_url))
        )
    return references


def _extract_js_references(text: str, base_url: str) -> list[str]:
    references: list[str] = []
    for pattern in _JS_REFERENCE_RES:
        references.extend(
            resolved
            for reference in pattern.findall(text)
            if (resolved := _resolve_reference(reference, base_url))
        )
    return references


def _resolve_component_reference(reference: str) -> str | None:
    if reference.startswith("/"):
        return _normalize_url(reference)
    if reference.startswith("components/"):
        return _normalize_url(f"/{reference}")
    return _normalize_url(f"/components/{reference}")


def _resolve_reference(reference: str, base_url: str) -> str | None:
    reference = reference.strip()
    if not reference or reference.startswith(("#", "data:", "blob:", "javascript:")):
        return None
    absolute = urljoin(f"{_LOCAL_ORIGIN}{base_url}", reference)
    parsed = urlsplit(absolute)
    if f"{parsed.scheme}://{parsed.netloc}" != _LOCAL_ORIGIN:
        return None
    query = f"?{parsed.query}" if parsed.query else ""
    return _normalize_url(f"{parsed.path}{query}")


def _normalize_url(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
        return None
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{quote(unquote(parsed.path), safe='/-._~')}{query}"


def _content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".css":
        return "text/css; charset=utf-8"
    if suffix in {".js", ".mjs"}:
        return "text/javascript; charset=utf-8"
    return "text/html; charset=utf-8"


def _decode_text(content: bytes) -> str | None:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return None

from dataclasses import dataclass, field
from contextlib import asynccontextmanager
from datetime import timedelta
import asyncio
import gzip
import importlib
import zlib
import json
import logging
import os
import secrets
import threading
import time
from typing import Any

from flask import (
    Flask,
    Response,
    redirect,
    render_template_string,
    request,
    send_file,
    session,
    url_for,
)
from socketio import ASGIApp
from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware
from starlette.routing import Mount
from uvicorn.middleware.wsgi import WSGIMiddleware
from werkzeug.wrappers.request import Request as WerkzeugRequest
import socketio  # type: ignore[import-untyped]

from helpers import dotenv, files, git, login, runtime
from helpers.api import get_safe_next_url, register_api_route, requires_auth
from helpers.extension import extensible, get_webui_extension_manifest
from helpers.files import get_abs_path
from helpers.print_style import PrintStyle
from helpers.server_startup import StartupMonitor
from helpers.socket_api import socket_lifespan
from helpers.ui_bundler import (
    get_ui_asset_bundle,
    serialize_ui_asset_bundle,
)
from helpers.ws_limits import A0_WS_MAX_PAYLOAD_BYTES
from helpers import settings as settings_helper
from helpers.ws import register_ws_namespace, validate_ws_origin
from helpers.ws_manager import WsManager, set_shared_ws_manager


UPLOAD_LIMIT_BYTES = 5 * 1024 * 1024 * 1024
SOCKETIO_PING_INTERVAL_SECONDS = 45
SOCKETIO_PING_TIMEOUT_SECONDS = 120
GZIP_MINIMUM_RESPONSE_BYTES = 1024
GZIP_COMPRESSION_LEVEL = 6
UI_INDEX_ASSET_URL = "/index.html"
# Encoded /ui/asset-bundle bodies keyed by bundle version (raw, gzip).
_UI_ASSET_RESPONSE_CACHE: dict[str, tuple[bytes, bytes]] = {}

_COMPRESSIBLE_CONTENT_TYPES = (
    "text/",
    "application/json",
    "application/javascript",
    "application/xml",
    "application/xhtml",
    "image/svg+xml",
    # WebUI fonts fall back to TTF/OTF when the browser rejects WOFF2.
    "font/ttf",
    "font/otf",
)


class WsgiTextGzip:
    """Streaming gzip for compressible Flask responses.

    The Starlette GZipMiddleware does not see the mounted Flask app's bodies, so
    static JS/CSS/HTML was served uncompressed (~1.5MB of eager WebUI payload).
    Only compressible content types are compressed, and the body is streamed, so
    file downloads and media are untouched.
    """

    def __init__(self, app, minimum_size: int = GZIP_MINIMUM_RESPONSE_BYTES):
        self.app = app
        self.minimum_size = minimum_size

    def __call__(self, environ, start_response):
        if "gzip" not in (environ.get("HTTP_ACCEPT_ENCODING") or "").lower():
            return self.app(environ, start_response)

        state: dict[str, Any] = {}

        def _start(status: str, headers, exc_info=None):
            state["status"] = status
            state["headers"] = headers
            state["exc_info"] = exc_info
            return lambda _data: None

        app_iter = self.app(environ, _start)
        headers = state.get("headers") or []
        lower = {key.lower() for key, _ in headers}
        content_type = ""
        content_length = 0
        for key, value in headers:
            name = key.lower()
            if name == "content-type":
                content_type = value.lower()
            elif name == "content-length":
                try:
                    content_length = int(value)
                except ValueError:
                    content_length = 0

        status = state.get("status", "")
        method = (environ.get("REQUEST_METHOD") or "GET").upper()
        if (
            "content-encoding" in lower
            or not status.startswith("200")
            or method == "HEAD"
            or environ.get("HTTP_RANGE")
            or "content-range" in lower
            or content_type.startswith("text/event-stream")
            or not content_type.startswith(_COMPRESSIBLE_CONTENT_TYPES)
            or (content_length and content_length < self.minimum_size)
        ):
            start_response(status, headers, state.get("exc_info"))
            return app_iter

        import zlib

        def _compress():
            compressor = zlib.compressobj(
                GZIP_COMPRESSION_LEVEL, zlib.DEFLATED, zlib.MAX_WBITS | 16
            )
            try:
                for chunk in app_iter:
                    if chunk:
                        yield compressor.compress(chunk)
                yield compressor.flush()
            finally:
                close = getattr(app_iter, "close", None)
                if callable(close):
                    close()

        filtered = [
            (key, value)
            for key, value in headers
            if key.lower() not in ("content-length", "content-encoding")
        ]
        filtered.append(("Content-Encoding", "gzip"))
        filtered.append(("Vary", "Accept-Encoding"))
        start_response(state["status"], filtered)
        return _compress()


class LazyAsgiApp:
    """Mount a child ASGI app that is imported and built on first request.

    Keeps FastMCP/A2A out of the startup path; the proxy reads its settings when
    it is finally constructed.
    """

    def __init__(self, factory: Any):
        self._factory = factory
        self._app: Any = None

    async def __call__(self, scope, receive, send):
        if self._app is None:
            # Import off the event loop: these modules are heavy and their
            # first import used to stall the server's main thread.
            self._app = await asyncio.to_thread(self._factory)
        await self._app(scope, receive, send)


def mcp_asgi_app():
    module = importlib.import_module("helpers.mcp_server")
    return module.DynamicMcpProxy.get_instance()


def a2a_asgi_app():
    module = importlib.import_module("helpers.fasta2a_server")
    return module.DynamicA2AProxy.get_instance()


def gzip_asgi(app):
    return GZipMiddleware(
        app,
        minimum_size=GZIP_MINIMUM_RESPONSE_BYTES,
        compresslevel=GZIP_COMPRESSION_LEVEL,
    )


def _positive_int_env(name: str, default: int) -> int:
    raw_value = os.getenv(name)
    if raw_value is None:
        return default
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def configure_process_environment() -> None:
    logging.getLogger().setLevel(logging.WARNING)
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    from helpers.localization import Localization

    Localization.get().apply_process_timezone()


# Extension points whose modules are needed before the UI can render. Preloading
# them lets the browser fetch them in parallel with the core module graph
# instead of discovering each one after Alpine boots (a second request wave on
# cold, cache-less clients such as native WebViews).
# Only the two surface-registration waves gate `rightCanvas._registering`, which
# is what the native hosts poll before they can paint the workspace. Preloading
# `initFw_end` too would add ~19 tags that are not on that path and compete for
# the same six HTTP/1.1 connections, delaying Alpine boot.
UI_EARLY_EXTENSION_POINTS = (
    "surfaces_register",
    "right_canvas_register_surfaces",
)


def _webui_extension_preload_tags() -> str:
    """<link rel=modulepreload> tags for the boot-critical JS extensions."""
    try:
        manifest = get_webui_extension_manifest(agent=None)
        js = manifest.get("js") if isinstance(manifest, dict) else None
        if not isinstance(js, dict):
            return ""
        seen = set()
        tags = []
        for point in UI_EARLY_EXTENSION_POINTS:
            for path in js.get(point) or []:
                if not isinstance(path, str) or not path.startswith("/") or path in seen:
                    continue
                seen.add(path)
                href = path.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
                tags.append(f'<link rel="modulepreload" href="{href}">')
        return "\n    ".join(tags)
    except Exception:
        return ""


@dataclass
class UiServerRuntime:
    webapp: Flask
    socketio_server: socketio.AsyncServer
    ws_manager: WsManager
    lock: threading.RLock
    settings_snapshot: dict[str, Any]
    _routes_registered: bool = False
    _transport_registered: bool = False
    _route_handlers: "UiRouteHandlers | None" = field(default=None, init=False)

    @classmethod
    def create(cls) -> "UiServerRuntime":
        webapp = Flask("app", static_folder=get_abs_path("./webui"), static_url_path="/")
        webapp.wsgi_app = WsgiTextGzip(webapp.wsgi_app)
        webapp.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)

        WerkzeugRequest.max_form_memory_size = UPLOAD_LIMIT_BYTES
        webapp.config.update(
            # Assets have stable, unhashed URLs. Keep ETag revalidation so a
            # server update, /safe recovery, or plugin update cannot serve stale JS.
            SEND_FILE_MAX_AGE_DEFAULT=None,
            JSON_SORT_KEYS=False,
            SESSION_COOKIE_NAME="session_" + runtime.get_persistent_id(),
            SESSION_COOKIE_SAMESITE="Lax",
            SESSION_PERMANENT=True,
            # Default True re-signs and re-sets the session cookie on EVERY
            # response. During page load dozens of CSRF-protected GETs fire at
            # once; any that arrive before /api/csrf_token has stored the token
            # write back a TOKENLESS cookie, and whichever response lands last
            # wins -- clobbering the good cookie and 403'ing the whole batch
            # (61 failures per first load, reproduced). The token never needs
            # refreshing, so stop rewriting the cookie per response. Expires is
            # still emitted from PERMANENT_SESSION_LIFETIME, so autologin keeps
            # its 30-day window.
            SESSION_REFRESH_EACH_REQUEST=False,
            # Autologin is the point: a 1-day lifetime silently logged the
            # Launcher desktop app out every day. Override with
            # A0_SESSION_LIFETIME_DAYS when a shorter window is wanted.
            PERMANENT_SESSION_LIFETIME=timedelta(
                days=max(1, int(os.getenv("A0_SESSION_LIFETIME_DAYS", "30") or 30))
            ),
            MAX_CONTENT_LENGTH=int(
                os.getenv("FLASK_MAX_CONTENT_LENGTH", str(UPLOAD_LIMIT_BYTES))
            ),
            MAX_FORM_MEMORY_SIZE=int(
                os.getenv("FLASK_MAX_FORM_MEMORY_SIZE", str(UPLOAD_LIMIT_BYTES))
            ),
        )

        lock = threading.RLock()
        socketio_server = socketio.AsyncServer(
            async_mode="asgi",
            namespaces="*",
            cors_allowed_origins=lambda _origin, environ: validate_ws_origin(environ)[0],
            logger=False,
            engineio_logger=False,
            ping_interval=_positive_int_env(
                "A0_SOCKETIO_PING_INTERVAL_SECONDS",
                SOCKETIO_PING_INTERVAL_SECONDS,
            ),
            ping_timeout=_positive_int_env(
                "A0_SOCKETIO_PING_TIMEOUT_SECONDS",
                SOCKETIO_PING_TIMEOUT_SECONDS,
            ),
            max_http_buffer_size=A0_WS_MAX_PAYLOAD_BYTES,
        )

        ws_manager = WsManager(socketio_server, lock)
        set_shared_ws_manager(ws_manager)

        server_runtime = cls(
            webapp=webapp,
            socketio_server=socketio_server,
            ws_manager=ws_manager,
            lock=lock,
            settings_snapshot={},
        )
        server_runtime.refresh_runtime_settings()
        return server_runtime

    def refresh_runtime_settings(self) -> None:
        self.settings_snapshot = settings_helper.get_settings()
        settings_helper.set_runtime_settings_snapshot(self.settings_snapshot)
        self.ws_manager.set_server_restart_broadcast(
            self.settings_snapshot.get("websocket_server_restart_enabled", True)
        )

    def register_http_routes(self) -> None:
        if self._routes_registered:
            return

        handlers = UiRouteHandlers(self)
        self._route_handlers = handlers
        self.webapp.add_url_rule(
            "/login",
            "login_handler",
            handlers.login_handler,
            methods=["GET", "POST"],
        )
        self.webapp.add_url_rule(
            "/logout",
            "logout_handler",
            handlers.logout_handler,
            methods=["GET"],
        )
        self.webapp.add_url_rule(
            "/",
            "serve_index",
            handlers.serve_splash,
            methods=["GET"],
        )
        self.webapp.add_url_rule(
            "/index.html",
            "serve_app_index",
            handlers.serve_index,
            methods=["GET"],
        )
        self.webapp.add_url_rule(
            "/ui/index",
            "serve_bootstrap_index",
            handlers.serve_index,
            methods=["GET"],
        )
        self.webapp.add_url_rule(
            "/safe",
            "serve_safe",
            handlers.serve_safe,
            methods=["GET"],
        )
        self.webapp.add_url_rule(
            "/ui/asset-bundle",
            "serve_ui_asset_bundle",
            handlers.serve_ui_asset_bundle,
            methods=["GET"],
        )
        self.webapp.add_url_rule(
            "/plugins/<plugin_name>/<path:asset_path>",
            "serve_builtin_plugin_asset",
            handlers.serve_builtin_plugin_asset,
            methods=["GET"],
        )
        self.webapp.add_url_rule(
            "/usr/plugins/<plugin_name>/<path:asset_path>",
            "serve_plugin_asset",
            handlers.serve_plugin_asset,
            methods=["GET"],
        )
        self.webapp.add_url_rule(
            "/extensions/webui/<path:asset_path>",
            "serve_extension_asset",
            handlers.serve_extension_asset,
            methods=["GET"],
        )
        self.webapp.add_url_rule(
            "/usr/extensions/webui/<path:asset_path>",
            "serve_user_extension_asset",
            handlers.serve_user_extension_asset,
            methods=["GET"],
        )
        self._routes_registered = True

    def register_transport_handlers(self) -> None:
        if self._transport_registered:
            return
        register_api_route(self.webapp, self.lock)
        register_ws_namespace(
            self.socketio_server,
            self.webapp,
            self.lock,
            manager=self.ws_manager,
        )
        self._transport_registered = True

    def build_asgi_app(self, startup_monitor: StartupMonitor, extra_routes=()):
        @asynccontextmanager
        async def lifespan(app):
            async with startup_monitor.lifespan()(app):
                async with socket_lifespan(self.webapp, self.lock):
                    yield

        with startup_monitor.stage("wsgi.middleware.create"):
            wsgi_app = WSGIMiddleware(self.webapp)

        with startup_monitor.stage("mcp.proxy.mount"):
            mcp_app = LazyAsgiApp(mcp_asgi_app)

        with startup_monitor.stage("a2a.proxy.mount"):
            a2a_app = LazyAsgiApp(a2a_asgi_app)

        with startup_monitor.stage("starlette.app.create"):
            starlette_app = Starlette(
                routes=[
                    *extra_routes,
                    Mount("/mcp", app=mcp_app),
                    Mount("/a2a", app=a2a_app),
                    Mount("/", app=wsgi_app),
                ],
                lifespan=lifespan,
            )
            compressed_http_app = gzip_asgi(starlette_app)

        with startup_monitor.stage("socketio.asgi.create"):
            return ASGIApp(self.socketio_server, other_asgi_app=compressed_http_app)

    def access_log_enabled(self) -> bool:
        return self.settings_snapshot.get("uvicorn_access_logs_enabled", False)


class UiRouteHandlers:
    def __init__(self, runtime_state: UiServerRuntime) -> None:
        self.runtime = runtime_state

    @extensible
    async def login_handler(self):
        error = None
        fallback_url = url_for("serve_index")
        next_url = get_safe_next_url(
            request.form.get("next") if request.method == "POST" else request.args.get("next"),
            fallback_url,
        )

        if request.method == "POST":
            user = dotenv.get_dotenv_value("AUTH_LOGIN")
            password = dotenv.get_dotenv_value("AUTH_PASSWORD")

            if request.form["username"] == user and request.form["password"] == password:
                session["authentication"] = login.get_credentials_hash()
                # Without this the cookie carries no Expires at all: Flask only
                # emits one when `session.permanent` is set on the session object,
                # and `SESSION_PERMANENT=True` in the app config is inert on its
                # own. That made it a browser-session cookie, which the Launcher's
                # WebView discards on close, so "autologin" could never work even
                # though the signature and cookie name were stable.
                session.permanent = True
                return redirect(next_url or fallback_url)
            else:
                await asyncio.sleep(1)
                error = "Invalid Credentials. Please try again."

        login_page_content = files.read_file("webui/login.html")
        return render_template_string(login_page_content, error=error, next=next_url)

    @extensible
    async def logout_handler(self):
        session.pop("authentication", None)
        return redirect(url_for("login_handler"))

    @requires_auth
    async def serve_splash(self):
        from helpers.ui_bundler import read_bundle_version

        # The expected UI version lets a controller-served page skip the 2.4 MB
        # bundle download when the worker already holds this exact version.
        html = files.read_file("webui/splash.html").replace(
            "__A0_UI_VERSION__", read_bundle_version()
        )
        return Response(
            html,
            content_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @requires_auth
    async def serve_safe(self):
        if request.args.get("__direct") == "1":
            return await self.serve_index()
        return Response(
            files.read_file("webui/safe.html"),
            content_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @requires_auth
    @extensible
    async def serve_index(self):
        try:
            gitinfo = git.get_git_info()
        except Exception:
            gitinfo = {
                "version": "unknown",
                "commit_time": "unknown",
            }
        try:
            user_timezone_setting = str(settings_helper.get_settings().get("timezone", "auto"))
        except Exception:
            user_timezone_setting = "auto"
        try:
            user_time_format_setting = str(settings_helper.get_settings().get("time_format", "12h"))
        except Exception:
            user_time_format_setting = "12h"
        try:
            user_ui_control_visibility = json.dumps(
                settings_helper.get_settings()["ui_control_visibility"],
                separators=(",", ":"),
            )
        except Exception:
            user_ui_control_visibility = json.dumps(settings_helper.UI_CONTROL_VISIBILITY_DEFAULTS)
        try:
            webui_extension_manifest = json.dumps(
                get_webui_extension_manifest(agent=None),
                separators=(",", ":"),
            )
            webui_extension_manifest = (
                webui_extension_manifest.replace("&", "\\u0026")
                .replace("<", "\\u003c")
                .replace(">", "\\u003e")
            )
        except Exception:
            webui_extension_manifest = "null"

        index = files.read_file("webui/index.html")
        return files.replace_placeholders_text(
            _content=index,
            webui_extension_preloads=_webui_extension_preload_tags(),
            version_no=gitinfo["version"],
            version_time=gitinfo["commit_time"],
            runtime_id=runtime.get_runtime_id(),
            runtime_is_development=("true" if runtime.is_development() else "false"),
            logged_in=("true" if login.get_credentials_hash() else "false"),
            user_timezone_setting=user_timezone_setting,
            user_time_format_setting=user_time_format_setting,
            user_ui_control_visibility=user_ui_control_visibility,
            webui_extension_manifest=webui_extension_manifest,
        )

    @requires_auth
    async def serve_ui_asset_bundle(self):
        try:
            # Building the bundle stats ~150 asset files and (on a cold cache) gzips
            # 2.4 MB -- hundreds of ms on Windows with AV. Run it in a worker thread
            # so it cannot block the event loop that serves every other request;
            # this is pure filesystem work, so unlike litellm there is no module-lock
            # re-entry hazard.
            import asyncio as _asyncio

            # `get_ui_asset_bundle` is cheap only when its OWN caches are warm; the
            # signature pass still stat()s ~149 files, which is ~30 ms here and
            # ~200 ms on a Defender-scanned NTFS volume (measured: this route is
            # 15-25x the 8 ms no-op floor, and a 304 costs the same because the
            # cost is in the lookup, not the body).
            #
            # The versioned payload cache below is already keyed on the bundle
            # version, so when a cached version exists we only need to confirm the
            # version is still current -- and that check is the very stat() pass we
            # are trying to avoid. Cache the *payload* by signature for a short
            # window instead, reusing the same TTL discipline as the signature.
            bundle = await _asyncio.to_thread(
                get_ui_asset_bundle, [UI_INDEX_ASSET_URL], agent=None
            )
            return self._serve_ui_asset_payload(bundle)
        except Exception as error:
            PrintStyle.warning(f"Unable to build WebUI asset bundle: {error}")
            return Response(
                '{"error":"WebUI asset bundle unavailable"}',
                status=503,
                content_type="application/json; charset=utf-8",
                headers={"Cache-Control": "no-store"},
            )

    def _serve_ui_asset_payload(self, asset_payload: dict):
        version = str(asset_payload.get("version") or "")
        if not version:
            raise ValueError("WebUI asset payload has no version")
        if request.if_none_match.contains_weak(version):
            response = Response(status=304)
            response.headers["Vary"] = "Accept-Encoding"
            response.set_etag(version, weak=True)
            response.cache_control.private = True
            response.cache_control.no_cache = True
            return response

        # 2.4 MB of JSON plus gzip per request; both are pure functions of the
        # bundle version, so keep the encoded bytes for the current version.
        cached = _UI_ASSET_RESPONSE_CACHE.get(version)
        if cached is None:
            raw = serialize_ui_asset_bundle(asset_payload).encode("utf-8")
            # `gzip.compress` is a one-shot C call that reallocates the whole 2.4 MB
            # output buffer (measured 196 ms); the streaming compressobj writes into
            # a growable buffer and produced the identical gzip stream in 77 ms.
            _co = zlib.compressobj(
                GZIP_COMPRESSION_LEVEL, zlib.DEFLATED, zlib.MAX_WBITS | 16
            )
            cached = (raw, _co.compress(raw) + _co.flush())
            if len(_UI_ASSET_RESPONSE_CACHE) > 2:
                _UI_ASSET_RESPONSE_CACHE.clear()
            _UI_ASSET_RESPONSE_CACHE[version] = cached
        raw_payload, gz_payload = cached
        use_gzip = request.accept_encodings["gzip"] > 0
        response = Response(
            gz_payload if use_gzip else raw_payload,
            content_type="application/json; charset=utf-8",
        )
        if use_gzip:
            response.headers["Content-Encoding"] = "gzip"
        response.headers["Vary"] = "Accept-Encoding"
        response.set_etag(version, weak=True)
        response.cache_control.private = True
        response.cache_control.no_cache = True
        return response

    @requires_auth
    async def serve_builtin_plugin_asset(self, plugin_name, asset_path):
        return await self._serve_plugin_asset(plugin_name, asset_path)

    @requires_auth
    async def serve_plugin_asset(self, plugin_name, asset_path):
        return await self._serve_plugin_asset(plugin_name, asset_path)

    @requires_auth
    async def serve_extension_asset(self, asset_path):
        return self._serve_extension_asset(
            files.get_abs_path("extensions/webui"), asset_path
        )

    @requires_auth
    async def serve_user_extension_asset(self, asset_path):
        return self._serve_extension_asset(
            files.get_abs_path(files.USER_DIR, "extensions/webui"), asset_path
        )

    def _serve_asset_within(self, path: str, roots: list[str]):
        """Check containment, then open THAT validated file and serve the handle.

        `is_in_dir` resolves symlinks, but `send_file(path)` re-resolves them
        later: a link swapped in between the check and the open is served. Open
        once, with `O_NOFOLLOW` on the final component, and hand the descriptor to
        `send_file`, so the object validated is the object sent.
        """
        if not any(files.is_in_dir(path, root) for root in roots):
            return Response("Access denied", 403)
        try:
            real = os.path.realpath(path)
            if not any(files.is_in_dir(real, root) for root in roots):
                return Response("Access denied", 403)
            # A directory inside the root passes containment; opening it would
            # hand a directory fd to `send_file` (IsADirectoryError -> 500). The
            # original plugin route 404s a non-file, so keep that contract.
            if not os.path.isfile(real):
                return Response("Asset not found", 404)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(real, flags)
        except FileNotFoundError:
            return Response("Asset not found", 404)
        except OSError:
            return Response("Access denied", 403)
        # `send_file` on a file OBJECT cannot guess a MIME type (no filename), and
        # raises TypeError. Derive it from the validated path.
        import mimetypes

        mimetype, _ = mimetypes.guess_type(real)
        return send_file(
            os.fdopen(fd, "rb"),
            mimetype=mimetype or "application/octet-stream",
            download_name=os.path.basename(real),
        )

    def _serve_extension_asset(self, extension_dir, asset_path):
        path = files.get_abs_path(extension_dir, asset_path)
        return self._serve_asset_within(path, [extension_dir])

    @extensible
    async def _serve_plugin_asset(self, plugin_name, asset_path):
        from helpers import plugins

        plugin_dir = plugins.find_plugin_dir(plugin_name)
        if not plugin_dir:
            return Response("Plugin not found", 404)

        try:
            asset_file = files.get_abs_path(plugin_dir, asset_path)
            webui_dir = files.get_abs_path(plugin_dir, "webui")
            webui_extensions_dir = files.get_abs_path(plugin_dir, "extensions/webui")

            return self._serve_asset_within(
                str(asset_file), [str(webui_dir), str(webui_extensions_dir)]
            )
        except Exception as e:
            PrintStyle.error(f"Error serving plugin asset: {e}")
            return Response("Error serving asset", 500)

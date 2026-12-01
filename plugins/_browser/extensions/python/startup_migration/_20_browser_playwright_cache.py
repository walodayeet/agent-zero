from __future__ import annotations

import threading
from typing import Any

from helpers import virtual_desktop_routes
from helpers.extension import Extension
from helpers.print_style import PrintStyle
from plugins._browser import hooks
from plugins._browser.helpers.interactive_view import cleanup_stale_displays


_startup_migration_thread: threading.Thread | None = None


class BrowserPlaywrightCacheMigration(Extension):
    def execute(self, **kwargs):
        virtual_desktop_routes.install_route_hooks()
        _start_background_cache_migration()


def _start_background_cache_migration() -> threading.Thread:
    global _startup_migration_thread

    if _startup_migration_thread and _startup_migration_thread.is_alive():
        return _startup_migration_thread

    _startup_migration_thread = threading.Thread(
        target=_migrate_cache_safely,
        name="a0-browser-playwright-cache-migration",
        daemon=True,
    )
    _startup_migration_thread.start()
    return _startup_migration_thread


def _migrate_cache_safely() -> None:
    try:
        cleanup_stale_displays()
    except Exception as exc:
        PrintStyle.warning("Browser display cleanup failed:", exc)
    try:
        result = hooks.prepare_playwright_cache()
        _log_cache_migration_result(result)
        # (fork) warm the shared Chromium once, so the first Browser tool call is not cold.
        if result.get("binary"):
            _prewarm_browser()
    except Exception as exc:
        PrintStyle.warning("Browser Playwright cache migration failed:", exc)


def _prewarm_browser() -> None:
    """Start the shared Chromium once so the first Browser tool call is warm."""
    try:
        import asyncio

        from helpers import plugins

        cfg = plugins.get_plugin_config("_browser", None) or {}
        if not bool(cfg.get("prewarm_agent_browser", True)):
            return
        from plugins._browser.helpers.runtime import get_runtime

        async def _run() -> None:
            runtime = await get_runtime("__prewarm__")
            if runtime is not None:
                await runtime.call("ensure_started")

        asyncio.run(_run())
        PrintStyle.debug("Browser runtime prewarmed")
    except Exception as exc:
        PrintStyle.warning("Browser prewarm skipped:", exc)


def _log_cache_migration_result(result: dict[str, Any]) -> None:
    if result.get("errors"):
        PrintStyle.warning("Browser Playwright cache migration reported errors:", result["errors"])
    elif result.get("migrated") or result.get("removed"):
        PrintStyle.info("Browser Playwright cache prepared:", result)

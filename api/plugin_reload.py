"""Plugin dev reload API.

GET  -> watcher status
POST {"plugin": "name"} -> refresh modules and caches for that plugin
"""

from helpers.api import ApiHandler, Input, Output, Request


class PluginReloadApi(ApiHandler):
    @classmethod
    def get_methods(cls) -> list[str]:
        return ["GET", "POST"]

    async def process(self, input: Input, request: Request) -> Output:
        from helpers import plugin_dev

        if request.method == "GET":
            return plugin_dev.status()

        plugin = str(input.get("plugin") or request.args.get("plugin") or "").strip()
        if not plugin:
            raise ValueError("plugin is required")
        return plugin_dev.reload_plugin(plugin)

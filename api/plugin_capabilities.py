from helpers.api import ApiHandler, Input, Output, Request


class PluginCapabilitiesApi(ApiHandler):
    """Inspect, grant or revoke plugin capabilities.

    GET  -> {"mode": "shadow", "plugins": {name: status}}
    POST {"plugin": "x", "grant": ["llm.call"], "revoke": ["fs.write.any"]}
    """

    @classmethod
    def get_methods(cls) -> list[str]:
        return ["GET", "POST"]

    async def process(self, input: Input, request: Request) -> Output:
        from helpers import plugin_capabilities as caps
        from helpers import plugins as plugins_helper

        plugin = str(request.args.get("plugin") or input.get("plugin") or "").strip()
        if request.method == "GET":
            if plugin:
                return {"ok": True, **caps.grant_status(plugin)}
            names = sorted(str(name) for name in (plugins_helper.get_plugins_list() or []))
            return {
                "ok": True,
                "mode": caps.mode(),
                "capabilities": caps.CAPABILITIES,
                "plugins": {name: caps.grant_status(name) for name in names},
            }

        if not plugin:
            raise ValueError("plugin is required")
        for capability in input.get("grant") or []:
            caps.grant(plugin, str(capability))
        for capability in input.get("revoke") or []:
            caps.revoke(plugin, str(capability))
        return {"ok": True, **caps.grant_status(plugin)}

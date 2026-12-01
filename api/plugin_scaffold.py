from helpers.api import ApiHandler, Input, Output, Request


class PluginScaffold(ApiHandler):
    """Create a plugin tree from a JSON spec (agent-friendly plugin authoring)."""

    async def process(self, input: Input, request: Request) -> Output:
        from helpers.plugin_scaffold import scaffold

        spec = input.get("spec") if isinstance(input.get("spec"), dict) else input
        return scaffold(
            spec or {},
            root=input.get("root") or None,
            force=bool(input.get("force")),
        )

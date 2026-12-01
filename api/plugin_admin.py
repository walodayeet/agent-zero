"""One admin surface for the plugin system.

POST {"action": "...", ...}. Actions are thin wrappers over the helper modules so
agents and the CLI (`scripts/plugin_admin.py`) share one contract:

    status                      gate mode, dev watcher, plugin count
    capabilities                grant_status / diff / infer
    grant, revoke               capability grants
    reload                      reload one plugin (or all) after edits
    conformance                 run the conformance report for one plugin
    telemetry                   per-plugin latency/error summary
    sign, verify, trust_add, trust_remove
    set_export, set_diff, set_verify
    migrate                     run pending data migrations (dry_run supported)
    settings_generate           render webui/config.html from settings_schema
"""

from helpers.api import ApiHandler, Input, Output, Request


class PluginAdmin(ApiHandler):
    async def process(self, input: Input, request: Request) -> Output:
        action = str(input.get("action") or request.args.get("action") or "status").strip()
        plugin = str(input.get("plugin") or request.args.get("plugin") or "").strip()

        if action == "status":
            from helpers import plugin_dev, plugin_capabilities, plugins

            return {
                "ok": True,
                "gate": plugin_capabilities.mode(),
                "dev": plugin_dev.status(),
                "plugins": len(plugins.get_plugins_list() or []),
            }

        if action in {"capabilities", "diff", "infer", "grant", "revoke"}:
            from helpers import plugin_capabilities as caps

            if action == "capabilities":
                return {"ok": True, **caps.grant_status(plugin)} if plugin else {
                    "ok": True,
                    "mode": caps.mode(),
                    "capabilities": caps.CAPABILITIES,
                }
            if action == "diff":
                return {"ok": True, **caps.capability_diff(plugin)}
            if action == "infer":
                from helpers import plugins

                plugin_dir = plugins.find_plugin_dir(plugin)
                if not plugin_dir:
                    raise ValueError(f"Plugin not found: {plugin}")
                return {"ok": True, **caps.infer_capabilities(plugin_dir)}
            for capability in input.get("grant") or ([input["capability"]] if input.get("capability") else []):
                caps.grant(plugin, str(capability))
            for capability in input.get("revoke") or []:
                caps.revoke(plugin, str(capability))
            return {"ok": True, **caps.grant_status(plugin)}

        if action == "reload":
            from helpers import plugin_dev

            return {"ok": True, **plugin_dev.reload_plugin(plugin)}

        if action == "conformance":
            from helpers import plugin_conformance

            return {"ok": True, **plugin_conformance.run(plugin)}

        if action == "telemetry":
            from helpers import plugin_telemetry

            hours = float(input.get("window_hours") or 24)
            return {"ok": True, "summary": plugin_telemetry.summary(hours), "report": plugin_telemetry.report_text(hours)}

        if action in {"sign", "verify", "trust_add", "trust_remove"}:
            from helpers import plugin_signature, plugins

            if action in {"sign", "verify"}:
                plugin_dir = plugins.find_plugin_dir(plugin)
                if not plugin_dir:
                    raise ValueError(f"Plugin not found: {plugin}")
            if action == "sign":
                private_pem = input.get("private_pem")
                if not private_pem:
                    raise ValueError("private_pem is required")
                return {"ok": True, "path": plugin_signature.sign_plugin(plugin_dir, private_pem)}
            if action == "verify":
                if input.get("public_pem"):
                    result = plugin_signature.verify_plugin(plugin_dir, input["public_pem"])
                else:
                    result = plugin_signature.verify_with_trusted(plugin_dir)
                return {"ok": bool(result.get("ok")), **result}
            if action == "trust_add":
                plugin_signature.add_trusted_key(str(input.get("name") or plugin), input["public_pem"])
                return {"ok": True, "keys": [entry.get("name") for entry in plugin_signature.load_trusted_key_entries()]}
            if plugin_signature.remove_trusted_key(str(input.get("name") or plugin)):
                return {"ok": True}
            raise ValueError("trusted key not found")

        if action in {"set_export", "set_diff", "set_verify"}:
            from helpers import plugin_set

            handler = {
                "set_export": plugin_set.export_set,
                "set_diff": plugin_set.diff_set,
                "set_verify": plugin_set.verify_set,
            }[action]
            return {"ok": True, **handler(input.get("path") or None)}

        if action == "migrate":
            from helpers import plugin_migrations

            return {"ok": True, **plugin_migrations.run(plugin, dry_run=bool(input.get("dry_run")))}

        if action == "settings_generate":
            from helpers import plugin_settings_schema, plugins

            plugin_dir = plugins.find_plugin_dir(plugin)
            if not plugin_dir:
                raise ValueError(f"Plugin not found: {plugin}")
            schema = input.get("schema") or []
            path = plugin_settings_schema.write_config_html(
                plugin_dir, schema, overwrite=bool(input.get("overwrite"))
            )
            return {"ok": True, "path": path}

        raise ValueError(f"Unknown plugin admin action: {action}")

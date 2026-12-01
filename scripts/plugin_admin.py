#!/usr/bin/env python3
"""CLI for the Agent Zero plugin admin surface (mirrors /api/plugin_admin).

    python scripts/plugin_admin.py status
    python scripts/plugin_admin.py conformance --plugin my_plugin
    python scripts/plugin_admin.py infer --plugin my_plugin
    python scripts/plugin_admin.py telemetry --window-hours 12
    python scripts/plugin_admin.py migrate --plugin my_plugin --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ACTIONS = {
    "status", "capabilities", "diff", "infer", "grant", "revoke", "reload",
    "conformance", "telemetry", "sign", "verify", "trust_add", "trust_remove",
    "set_export", "set_diff", "set_verify", "migrate", "settings_generate",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plugin admin")
    parser.add_argument("action", choices=sorted(ACTIONS))
    parser.add_argument("--plugin", default="")
    parser.add_argument("--capability", action="append", default=[])
    parser.add_argument("--window-hours", type=float, default=24.0)
    parser.add_argument("--path", default="")
    parser.add_argument("--private-pem", default="")
    parser.add_argument("--public-pem", default="")
    parser.add_argument("--name", default="")
    parser.add_argument("--schema", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(argv)

    # Reuse the API handler so the CLI cannot drift from the HTTP surface.
    import threading

    from flask import Flask, request

    from api.plugin_admin import PluginAdmin

    app = Flask("plugin_admin")
    handler = PluginAdmin(app, threading.Lock())
    payload = {
        "action": args.action,
        "plugin": args.plugin,
        "window_hours": args.window_hours,
    }
    if args.capability:
        key = "revoke" if args.action == "revoke" else "grant"
        payload[key] = args.capability
    if args.path:
        payload["path"] = args.path
    if args.private_pem:
        payload["private_pem"] = args.private_pem
    if args.public_pem:
        payload["public_pem"] = args.public_pem
    if args.name:
        payload["name"] = args.name
    if args.schema:
        payload["schema"] = json.loads(args.schema)
    payload["dry_run"] = args.dry_run
    payload["overwrite"] = args.overwrite

    with app.test_request_context("/api/plugin_admin", method="POST"):
        result = asyncio.run(handler.process(payload, request))
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())

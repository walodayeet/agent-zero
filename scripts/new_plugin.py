#!/usr/bin/env python3
"""Create a valid Agent Zero plugin tree from a JSON spec.

Usage:
    python scripts/new_plugin.py --name my_plugin --tool run --hook monologue_end
    python scripts/new_plugin.py --spec plugin.json --target usr --force

Every stub is a working contract: manifest with capability declarations,
lifecycle hooks, tool + prompt, extension stubs, an API handler and a test.
Reference: docs/guides/plugin-capabilities.md and docs/guides/create-plugin.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scaffold an Agent Zero plugin")
    parser.add_argument("--spec", help="JSON spec file (or '-' for stdin)")
    parser.add_argument("--name")
    parser.add_argument("--title")
    parser.add_argument("--description", default="")
    parser.add_argument("--capabilities", default="", help="comma separated capability ids")
    parser.add_argument("--tool", action="append", default=[], dest="tools")
    parser.add_argument("--hook", action="append", default=[], dest="hooks")
    parser.add_argument("--webui", action="append", default=[], dest="webui")
    parser.add_argument("--api", action="append", default=[], dest="api")
    parser.add_argument("--prompt", action="append", default=[], dest="prompts")
    parser.add_argument("--settings-section", action="append", default=[], dest="settings_sections")
    parser.add_argument("--target", choices=["usr", "bundled"], default="usr")
    parser.add_argument("--root", help="plugin parent directory override")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)

    if args.spec:
        raw = sys.stdin.read() if args.spec == "-" else Path(args.spec).read_text(encoding="utf-8")
        spec = json.loads(raw)
    else:
        if not args.name:
            parser.error("--name is required unless --spec is used")
        spec = {
            "name": args.name,
            "title": args.title,
            "description": args.description,
            "capabilities": [c.strip() for c in args.capabilities.split(",") if c.strip()],
            "tools": args.tools,
            "hooks": args.hooks,
            "webui": args.webui,
            "api": args.api,
            "prompts": args.prompts,
            "settings_sections": args.settings_sections,
            "target": args.target,
        }

    from helpers.plugin_scaffold import scaffold

    if args.target and "target" not in spec:
        spec["target"] = args.target
    result = scaffold(spec, root=args.root, force=args.force)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""CLI: static conformance checks for an Agent Zero plugin.

    python scripts/plugin_conformance.py <plugin> [--json]

Exit code is 1 when any check fails, 0 otherwise (warnings do not fail).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from helpers import plugin_conformance


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="plugin_conformance",
        description="Check an Agent Zero plugin for manifest, hook and packaging problems.",
    )
    parser.add_argument("plugin", help="plugin directory name, e.g. a0_mcp_server")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)

    try:
        report = plugin_conformance.run(args.plugin)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"plugin: {report['plugin']}")
        for check in report["checks"]:
            print(f"  [{check['status']:4}] {check['id']:12} {check['detail']}")
        print("ok" if report["ok"] else "FAILED")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

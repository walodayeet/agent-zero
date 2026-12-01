#!/usr/bin/env python3
"""Local plugin smoke harness.

Validates plugin manifests and Python syntax for bundled and installed plugins.
Use ``--catalog`` to fetch the marketplace index metadata without installing
remote code. This is a load/contract smoke test, not a behavioral integration
test.
"""

from __future__ import annotations

import argparse
import json
import py_compile
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOG_URL = (
    "https://github.com/agent0ai/a0-plugins/releases/download/"
    "generated-index/index.json"
)


def _manifest(path: Path) -> dict:
    try:
        import yaml
    except Exception as exc:
        raise RuntimeError("PyYAML is required for plugin manifests") from exc
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("plugin.yaml must be a mapping")
    return data


def check_plugin(plugin_dir: Path) -> dict:
    result = {"plugin": plugin_dir.name, "path": str(plugin_dir), "errors": []}
    manifest = plugin_dir / "plugin.yaml"
    if not manifest.is_file():
        result["errors"].append("missing plugin.yaml")
        return result
    try:
        meta = _manifest(manifest)
        if not str(meta.get("name") or "").strip():
            result["errors"].append("plugin.yaml missing name")
    except Exception as exc:
        result["errors"].append(f"manifest: {exc}")
    for source in plugin_dir.rglob("*.py"):
        if "__pycache__" in source.parts:
            continue
        try:
            py_compile.compile(
                str(source),
                cfile=str(Path(tempfile.gettempdir()) / f"a0-smoke-{source.stem}.pyc"),
                doraise=True,
            )
        except Exception as exc:
            result["errors"].append(f"{source.relative_to(plugin_dir)}: {exc}")
    result["ok"] = not result["errors"]
    return result


def catalog(limit: int = 0) -> dict:
    req = urllib.request.Request(CATALOG_URL, headers={"User-Agent": "AgentZero"})
    with urllib.request.urlopen(req, timeout=30) as response:
        data = json.loads(response.read().decode("utf-8"))
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        raise ValueError("catalog missing plugins map")
    names = sorted(plugins)
    if limit:
        names = names[:limit]
    return {"count": len(plugins), "sample": names}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", action="append", default=[])
    parser.add_argument("--catalog", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    roots = [Path(item) for item in args.root] or [ROOT / "plugins", ROOT / "usr" / "plugins"]
    results = []
    for root in roots:
        if not root.exists():
            continue
        for child in sorted(root.iterdir()):
            if child.is_dir() and (child / "plugin.yaml").is_file():
                results.append(check_plugin(child))
    failed = [item for item in results if not item["ok"]]
    payload = {
        "local_plugins": len(results),
        "local_failed": len(failed),
        "failures": failed,
    }
    if args.catalog:
        try:
            payload["catalog"] = catalog(args.limit)
        except Exception as exc:
            payload["catalog_error"] = str(exc)
    print(json.dumps(payload, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

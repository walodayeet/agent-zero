#!/usr/bin/env python
"""Register the cross-harness MCP server in Agent Zero, OMP and Hermes.

Config files differ in shape — `usr/settings.json` stores `mcp_servers` as a JSON
*string*, OMP uses a normal object, Hermes uses YAML — and a hand-edit of any of
them can break the whole file (Hermes once failed to start with "Missing closing
'quote at line 270"). So: parse, mutate, dump, re-parse to prove it, and keep a
timestamped backup next to the original before an atomic replace.

Usage:
    python scripts/mcp_register.py            # apply to every harness found
    python scripts/mcp_register.py --dry-run  # show what would change
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ENTRY = {
    "command": str(REPO / ".venv" / "bin" / "python"),
    "args": [str(REPO / "scripts" / "a0_mcp_server.py")],
    "cwd": str(REPO),
}
NAME = "a0-tools"


def _backup(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    shutil.copy2(path, backup)
    return backup


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def register_a0(settings_path: Path, entry: dict = ENTRY, dry_run: bool = False) -> str:
    """`mcp_servers` is a JSON string inside settings.json."""
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    servers = json.loads(data.get("mcp_servers") or '{"mcpServers": {}}')
    servers.setdefault("mcpServers", {})[NAME] = entry
    data["mcp_servers"] = json.dumps(servers, indent=4)
    if dry_run:
        return "would update mcp_servers in settings.json"
    _backup(settings_path)
    _atomic_write(settings_path, json.dumps(data, indent=2) + "\n")
    reparsed = json.loads(settings_path.read_text(encoding="utf-8"))
    assert NAME in json.loads(reparsed["mcp_servers"])["mcpServers"]
    return "settings.json: mcp_servers updated"


def register_omp(mcp_path: Path, entry: dict = ENTRY, dry_run: bool = False) -> str:
    data = json.loads(mcp_path.read_text(encoding="utf-8"))
    data.setdefault("mcpServers", {})[NAME] = {
        "command": entry["command"],
        "args": entry["args"],
    }
    if dry_run:
        return "would add mcpServers.a0-tools"
    _backup(mcp_path)
    _atomic_write(mcp_path, json.dumps(data, indent=2) + "\n")
    assert NAME in json.loads(mcp_path.read_text(encoding="utf-8"))["mcpServers"]
    return "mcp.json: a0-tools registered"


def hermes_block(entry: dict = ENTRY, indent: str = "  ") -> str:
    args = ", ".join(entry["args"])
    return (
        f"{indent}{NAME}:\n"
        f"{indent}{indent}command: {entry['command']}\n"
        f"{indent}{indent}args: [{args}]\n"
    )


def register_hermes(config_path: Path, entry: dict = ENTRY, dry_run: bool = False) -> str:
    """Insert the entry textually so the user's comments and formatting survive.

    A full YAML round-trip (safe_load/safe_dump) drops every comment in this
    hand-maintained gateway config, so the block is appended (or merged) as text
    and the result is re-parsed to prove it is still valid YAML.
    """
    import re

    import yaml

    original = config_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(original) or {}
    if not isinstance(parsed, dict):
        raise ValueError("config.yaml did not parse to a mapping")
    existing = parsed.get("mcp_servers")
    if existing is not None and not isinstance(existing, dict):
        raise ValueError("mcp_servers is not a mapping; fix it manually")
    if isinstance(existing, dict) and NAME in existing:
        return "config.yaml: a0-tools already registered"

    block = hermes_block(entry)
    match = re.search(r"^mcp_servers:\s*(?:#.*)?$", original, re.M)
    if match:
        # Append under the existing top-level key, after its current entries.
        tail = original[match.end():]
        lines = tail.splitlines(keepends=True)
        insert_at = 0
        for index, line in enumerate(lines):
            if not line.strip() or line.lstrip().startswith("#"):
                insert_at = index + 1
                continue
            if line.startswith((" ", "\t")):
                insert_at = index + 1
                continue
            break
        updated = (
            original[: match.end()]
            + "".join(lines[:insert_at])
            + block
            + "".join(lines[insert_at:])
        )
        if not updated.endswith("\n"):
            updated += "\n"
    else:
        separator = "" if original.endswith("\n") or not original else "\n"
        updated = f"{original}{separator}\nmcp_servers:\n{block}"
        if not updated.endswith("\n"):
            updated += "\n"

    if dry_run:
        return "would append mcp_servers.a0-tools as text (needs a gateway restart)"
    # Prove the edit before touching the file.
    reparsed = yaml.safe_load(updated) or {}
    if NAME not in (reparsed.get("mcp_servers") or {}):
        raise ValueError("textual insert did not produce a valid mcp_servers entry")
    _backup(config_path)
    _atomic_write(config_path, updated)
    assert NAME in (yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}).get("mcp_servers", {})
    return "config.yaml: a0-tools registered as text, comments preserved (restart the gateway)"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--only",
        default="a0,omp",
        help="comma-separated harnesses to touch (a0,omp,hermes). Hermes is opt-in: "
        "its config is hand-maintained and needs a gateway restart.",
    )
    parser.add_argument("--a0", default=str(REPO / "usr" / "settings.json"))
    parser.add_argument("--omp", default=str(Path.home() / ".omp" / "agent" / "mcp.json"))
    parser.add_argument("--hermes", default=str(Path.home() / ".hermes" / "config.yaml"))
    args = parser.parse_args()

    selected = {item.strip().lower() for item in str(args.only).split(",") if item.strip()}
    jobs = (("a0", register_a0, args.a0), ("omp", register_omp, args.omp), ("hermes", register_hermes, args.hermes))
    for label, fn, path in jobs:
        if label not in selected:
            print(f"{label}: skipped (not in --only)")
            continue
        target = Path(path)
        if not target.is_file():
            print(f"{label}: skipped (no {target})")
            continue
        try:
            print(f"{label}: {fn(target, dry_run=args.dry_run)}")
        except Exception as exc:  # one harness failing must not block the others
            print(f"{label}: FAILED {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python
"""Cross-harness MCP server: repo map, structured edits, verification, failure audit.

Why this exists: Agent Zero, Hermes and OMP each carry their own tool plumbing, and
anything written as a harness-native tool dies at the next harness swap. These four
capabilities are useful in all three, so they live behind one stdio MCP server that
any of them can mount.

Run with the Agent Zero venv (it needs `helpers.tokens` for budgeting):

    /home/walos/G/work/agent-zero-native/.venv/bin/python \
        /home/walos/G/work/agent-zero-native/scripts/a0_mcp_server.py

Tools:
  repo_map      token-budgeted symbol outline of a repository subtree
  apply_patch   validated search/replace edits, atomic per file
  verify        capture a failing reproduction, re-run it after a fix
  failure_audit cluster failed tool calls from Agent Zero turn journals
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from mcp.server.fastmcp import FastMCP  # noqa: E402

from usr.plugins.a0_repo_map.helpers import outline  # noqa: E402
from usr.plugins.a0_patch.helpers import patcher  # noqa: E402
from usr.plugins.a0_verify.helpers import verify as verify_core  # noqa: E402
from usr.plugins.a0_diagnostics.helpers import failures  # noqa: E402

server = FastMCP("a0-tools")

# In-memory baselines: the server process is the unit of work for `verify`.
_BASELINES: dict[str, dict] = {}


@server.tool()
def repo_map(
    path: str,
    action: str = "map",
    file: str = "",
    query: str = "",
    max_tokens: int = 4000,
    max_files: int = 400,
) -> str:
    """Outline a repository: files and their symbols, truncation reported explicitly.

    action: map (whole tree) | symbols (one file) | find (files whose symbols match).
    """
    root = os.path.abspath(path)
    if action == "symbols":
        target = file if os.path.isabs(file) else os.path.join(root, file)
        result = outline.outline_file(target)
        if result is None:
            return f"Cannot read {file}"
        return outline.FileOutline(target, result.symbols, result.lines).render()
    if action == "find":
        needle = query.strip().lower()
        if not needle:
            return "find requires `query`"
        hits = []
        for candidate in outline.iter_source_files(root, max_files=max_files):
            result = outline.outline_file(candidate)
            if result and any(needle in symbol.lower() for symbol in result.symbols):
                hits.append(os.path.relpath(candidate, root))
        return "\n".join(hits) or f"No symbols matching {needle!r}"
    return outline.build_map(root, max_files=max_files, max_tokens=max_tokens)


@server.tool()
def apply_patch(path: str, edits: list[dict], dry_run: bool = False) -> str:
    """Apply validated search/replace edits under `path`.

    Each edit: {path, old, new, all?, create?}. A hunk must match once unless
    `all` is set; one rejected hunk leaves that file untouched.
    """
    report = patcher.apply_edits(path, edits, dry_run=dry_run)
    return report.render()


OUTPUT_CAP = 4000


def _run_command(command: str, cwd: str, timeout_s: float) -> tuple[bool, str, bool]:
    """Run a command with a hard timeout; return (exit_ok, tail-capped output, timed_out)."""
    import signal
    import subprocess

    try:
        process = subprocess.Popen(
            command,
            shell=True,
            cwd=cwd or None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        return False, f"cannot start: {exc}", False
    try:
        stdout, _ = process.communicate(timeout=timeout_s)
        text = stdout or ""
        return process.returncode == 0, text[-OUTPUT_CAP:], False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except OSError:
            process.kill()
        try:
            stdout, _ = process.communicate(timeout=5)
        except Exception:
            stdout = ""
        return False, f"timed out after {timeout_s:.0f}s\n{(stdout or '')[-OUTPUT_CAP:]}", True


@server.tool()
def verify(
    action: str,
    label: str = "",
    command: str = "",
    cwd: str = "",
    timeout_s: float = 120.0,
) -> str:
    """Capture a failing reproduction, then prove the same command changed.

    action: start (record baseline) | check (re-run and compare) | list.
    Commands are bounded by `timeout_s` and their output is tail-capped.
    """
    if action == "list":
        return "\n".join(sorted(_BASELINES)) or "no baselines recorded"
    if action == "start":
        if not command.strip():
            return "start requires `command`"
        ok, output, timed_out = _run_command(command, cwd, timeout_s)
        key = label or command[:40]
        _BASELINES[key] = {"command": command, "output": output, "ok": ok}
        suffix = " (timed out)" if timed_out else ""
        return f"baseline '{key}' recorded (exit_ok={ok}){suffix}"
    key = label or command[:40]
    baseline = _BASELINES.get(key)
    if baseline is None:
        return f"no baseline '{key}'; call start first"
    ok, current, timed_out = _run_command(baseline["command"], cwd, timeout_s)
    if timed_out:
        return f"FAIL: re-run {current.splitlines()[0]}\nbefore: {baseline['output'][:400]}"
    passed, reason = verify_core.compare(baseline, current, exit_ok=ok)
    verdict = "PASS" if passed else "FAIL"
    return f"{verdict}: {reason}\nbefore: {baseline['output'][:400]}\nafter: {current[:400]}"


@server.tool()
def failure_audit(chats_dir: str = "", limit: int = 50, min_count: int = 1) -> str:
    """Cluster failed tool calls across Agent Zero turn journals."""
    import glob
    import json

    base = chats_dir or os.path.join(ROOT, "usr", "chats")
    journals = sorted(glob.glob(os.path.join(base, "*", "turn-journal.jsonl")))[: max(1, limit)]
    events: list[dict] = []
    for journal in journals:
        try:
            with open(journal, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if line:
                        events.append(json.loads(line))
        except (OSError, ValueError):
            continue
    rows = failures.cluster_failures(events)
    rows = [row for row in rows if row.get("count", 0) >= min_count][:15]
    if not rows:
        return f"No failed tool calls above min_count={min_count} in {len(journals)} journal(s)."
    lines = [f"# Failures across {len(journals)} journal(s)", "count | tool | signature"]
    lines += [f"{row['count']} | {row['tool']} | {row.get('signature', '-')}" for row in rows]
    return "\n".join(lines)


if __name__ == "__main__":
    server.run()

"""Measure the real per-turn prompt tail on the live instance.

Read-only: reads `usr/metrics/turns.jsonl` and, for a given context, prints
prompt / cached / uncached / first_chunk per API call so the mutable tail can be
compared against the static head. Also reports prompt composition
(system | protocol | history | extras) for the current config.

Usage:
    python scripts/bench/live_tail_probe.py --context <ctx>
    python scripts/bench/live_tail_probe.py --composition
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def turns_for(context: str) -> list[dict]:
    rows = []
    path = ROOT / "usr" / "metrics" / "turns.jsonl"
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except Exception:
            continue
        if record.get("context") != context:
            continue
        for event in record.get("events", []):
            if event.get("kind") != "api":
                continue
            usage = event.get("usage") or {}
            rows.append(
                {
                    "prompt": usage.get("prompt_tokens"),
                    "cached": (usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
                    "uncached": event.get("uncached_tokens"),
                    "first_chunk": event.get("first_chunk_s"),
                    "duration": event.get("duration_s"),
                }
            )
    return rows


def composition() -> dict:
    import asyncio

    from helpers import runtime, tokens
    from langchain_core.prompts import ChatPromptTemplate

    runtime.initialize()
    from agent import AgentConfig, AgentContext, LoopData

    async def build():
        ctx = AgentContext(config=AgentConfig(mcp_servers=""), type=None)
        try:
            agent = ctx.agent0
            loop = LoopData()
            loop.extras_temporary["current_datetime"] = agent.read_prompt(
                "agent.system.datetime.md", date_time="2026-01-01 00:00:00 UTC"
            )
            prompt = await agent.prepare_prompt(loop_data=loop)
            system_text = ChatPromptTemplate.from_messages(prompt[:1]).format()
            rest = ChatPromptTemplate.from_messages(prompt[1:]).format()
            extras_text = ChatPromptTemplate.from_messages(prompt[-1:]).format()
            return {
                "total": tokens.approximate_tokens(
                    ChatPromptTemplate.from_messages(prompt).format()
                ),
                "system": tokens.approximate_tokens(system_text),
                "messages_and_protocol": tokens.approximate_tokens(rest),
                "last_block_extras": tokens.approximate_tokens(extras_text),
                "messages": len(prompt),
            }
        finally:
            AgentContext.remove(ctx.id)

    return asyncio.run(build())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--context")
    parser.add_argument("--composition", action="store_true")
    args = parser.parse_args()

    if args.composition:
        print(json.dumps(composition(), indent=2))
    if args.context:
        rows = turns_for(args.context)
        for index, row in enumerate(rows, 1):
            print(
                f"turn{index}: prompt={row['prompt']} cached={row['cached']} "
                f"uncached={row['uncached']} first_chunk={row['first_chunk']} "
                f"dur={row['duration']}"
            )
        if not rows:
            print("no turns recorded for that context")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

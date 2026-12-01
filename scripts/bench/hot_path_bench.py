"""Reproducible hot-path benchmarks for the stream and prompt micro-optimizations.

Run: python scripts/bench/hot_path_bench.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from helpers import extract_tools, responses_history  # noqa: E402
from langchain_core.prompts import ChatPromptTemplate  # noqa: E402


def _tool_message(arg_chars: int) -> str:
    payload = {"tool_name": "code_execution_tool", "tool_args": {"runtime": "python"}}
    payload["tool_args"]["code"] = "\n".join(
        f'def f{i}():\n    return {{"k": [1, 2, {{"n": {i}}}]}}' for i in range(arg_chars // 40)
    )
    return json.dumps(payload, separators=(",", ":"))


def bench_stream_parse(arg_chars: int = 20000, chunk_sizes=(1, 16, 64, 256)) -> dict:
    message = _tool_message(arg_chars)

    by_chunk = {}
    for size in chunk_sizes:
        pieces = [message[i : i + size] for i in range(0, len(message), size)]
        started = time.perf_counter()
        full = ""
        hits = 0
        for piece in pieces:
            full += piece
            if extract_tools.extract_tool_request(full) is not None:
                hits += 1
        ungated = time.perf_counter() - started

        scanned = extract_tools.ToolRequestScanner()
        started = time.perf_counter()
        full = ""
        gated_hits = 0
        for piece in pieces:
            full += piece
            if scanned.feed(full) and extract_tools.extract_tool_request(full) is not None:
                gated_hits += 1
        gated = time.perf_counter() - started
        by_chunk[str(size)] = {
            "fragments": len(pieces),
            "hits": hits,
            "gated_hits": gated_hits,
            "ungated_s": round(ungated, 4),
            "gated_s": round(gated, 4),
            "speedup": round(ungated / gated, 1) if gated else None,
        }

    fragments = list(message)

    started = time.perf_counter()
    full = ""
    for fragment in fragments:
        full += fragment
        extract_tools.extract_tool_request(full)
    ungated = time.perf_counter() - started

    scanned = extract_tools.ToolRequestScanner()
    started = time.perf_counter()
    full = ""
    hits = 0
    for fragment in fragments:
        full += fragment
        if scanned.feed(full) and extract_tools.extract_tool_request(full) is not None:
            hits += 1
    gated = time.perf_counter() - started

    prose = "The answer is a normal sentence without any json envelope. " * (arg_chars // 60)
    started = time.perf_counter()
    full = ""
    for fragment in prose:
        full += fragment
        extract_tools.extract_tool_request(full)
    prose_ungated = time.perf_counter() - started

    scanned = extract_tools.ToolRequestScanner()
    started = time.perf_counter()
    full = ""
    for fragment in prose:
        full += fragment
        scanned.feed(full)
    prose_gated = time.perf_counter() - started

    return {
        "message_chars": len(message),
        "by_chunk_size": by_chunk,
        "fragments": len(fragments),
        "tool_detect_hits": hits,
        "tool_args_ungated_s": round(ungated, 4),
        "tool_args_gated_s": round(gated, 4),
        "tool_args_speedup": round(ungated / gated, 1) if gated else None,
        "prose_chars": len(prose),
        "prose_ungated_s": round(prose_ungated, 4),
        "prose_gated_s": round(prose_gated, 4),
        "prose_speedup": round(prose_ungated / prose_gated, 1) if prose_gated else None,
    }


def bench_replay_snapshot(history_chars: int = 350_000, messages: int = 700) -> dict:
    """Cost of the Responses replay snapshot that Chat turns never read."""
    from helpers import history as history_module

    block = "x" * max(1, history_chars // messages)
    raw = [
        {
            "ai": bool(index % 2),
            "content": {"text": block},
        }
        for index in range(messages)
    ]
    loop = type("Loop", (), {})()

    started = time.perf_counter()
    rendered = history_module.output_langchain(raw)
    convert_s = time.perf_counter() - started

    loop.history_output = raw
    loop.params_temporary = {}
    started = time.perf_counter()
    responses_history.remember_prompt(loop, "", rendered[0], raw)
    remember_s = time.perf_counter() - started

    return {
        "messages": messages,
        "chars": sum(len(item["content"]["text"]) for item in raw),
        "output_langchain_s": round(convert_s, 4),
        "remember_prompt_s": round(remember_s, 4),
        "saved_per_chat_iteration_s": round(remember_s, 4),
    }


def bench_prompt_render(history_chars: int = 350_000, messages: int = 700) -> dict:
    block = "y" * max(1, history_chars // messages)
    items = [{"ai": bool(index % 2), "content": block} for index in range(messages)]

    from helpers import history as history_module

    started = time.perf_counter()
    rendered = history_module.output_langchain(items)
    ChatPromptTemplate.from_messages(rendered).format()
    full_s = time.perf_counter() - started
    return {
        "messages": messages,
        "chars": sum(len(item["content"]) for item in items),
        "render_s": round(full_s, 4),
    }


def main() -> int:
    report = {
        "stream_parse": bench_stream_parse(),
        "replay_snapshot": bench_replay_snapshot(),
        "prompt_render": bench_prompt_render(),
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

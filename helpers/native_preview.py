"""Live tool-call preview for native (function-calling) model streams.

The transport emits an incremental canonical JSON envelope while a tool call's
arguments are still arriving, e.g. ``{"tool_name":"code_execution_tool",
"tool_args":{"runtime":"python","code":"import os...``. The WebUI used to show
nothing during that phase (the tool row only appeared once execution started),
which reads as a frozen turn. These helpers turn the partial envelope into a
step label so the generating row can be retitled live.
"""

from __future__ import annotations

import re
from typing import Any

_ENVELOPE_START = re.compile(r'\{\s*"(?:tool_name|thoughts|headline)"')
# A partial opener ('{', '{"', '{"tool_na') arrives before the full key does; it must
# not be shown, or the bubble keeps a stray brace for the rest of the turn.
_ENVELOPE_PARTIAL = re.compile(r"\{\s*\"?([a-z_]*)$")
_ENVELOPE_KEYS = ("tool_name", "thoughts", "headline")

_TOOL_NAME = re.compile(r'"tool_name"\s*:\s*"([^"]+)"')
_ARGS_START = re.compile(r'"tool_args"\s*:\s*')
_RUNTIME = re.compile(r'"runtime"\s*:\s*"([^"]+)"')
_CODE_START = re.compile(r'"code"\s*:\s*"')
_RESPONSE_TEXT_START = re.compile(r'"text"\s*:\s*"')

_SIMPLE_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}

_RUNTIME_LABELS = {
    "python": "Python code",
    "nodejs": "Node.js code",
    "terminal": "terminal command",
}


def tool_preview_state(text: Any) -> dict[str, Any] | None:
    """Best-effort state of an in-flight native tool call, or None.

    Returns ``{"tool_name", "step", "tool_args_preview"}``. Partial JSON is
    expected: the envelope is still streaming, so arguments are not parsed
    strictly — only the labels the UI needs are extracted.
    """
    raw = str(text or "")
    stripped = raw.lstrip()
    if not stripped.startswith("{"):
        return None
    match = _TOOL_NAME.search(raw)
    if not match:
        return None
    name = match.group(1)
    args = ""
    start = _ARGS_START.search(raw)
    if start:
        args = raw[start.end():].strip()
        # A closed preview ends with "}"; trim it for display.
        if args.endswith("}"):
            args = args[:-1].rstrip()

    step = f"Using {name}..."
    if name == "code_execution_tool":
        runtime_match = _RUNTIME.search(args)
        runtime = runtime_match.group(1) if runtime_match else ""
        label = _RUNTIME_LABELS.get(runtime, "code")
        code_match = _CODE_START.search(args)
        size = ""
        if code_match:
            written = len(args) - code_match.end()
            if written > 0:
                size = f" ({written})"
        step = f"Writing {label}...{size}"
    elif name == "parallel_tool_calls":
        # Batched envelope: count the leaf calls so the UI says "Using 2 tools"
        # instead of exposing the transport's internal name.
        count = args.count('"tool_name"') or 2
        step = f"Starting {count} tools..."

    return {"tool_name": name, "step": step, "tool_args_preview": args[:600]}


def _decode_partial_string(body: str) -> str:
    """Decode a JSON string body that may still be streaming.

    Stops at the closing quote; a truncated escape sequence (``\\`` or a short
    ``\\uXXXX``) at the end of the available text means "stop before it" — the
    caller usually retries with more characters on the next chunk.
    """
    out: list[str] = []
    index = 0
    size = len(body)
    while index < size:
        char = body[index]
        if char == '"':
            break
        if char != "\\":
            out.append(char)
            index += 1
            continue
        # Escape sequence: needs at least one following character.
        if index + 1 >= size:
            break
        esc = body[index + 1]
        if esc == "u":
            digits = body[index + 2 : index + 6]
            if len(digits) < 4:
                break
            try:
                point = int(digits, 16)
            except ValueError:
                break
            index += 6
            # Join a split surrogate pair when the low half is already here.
            if (
                0xD800 <= point <= 0xDBFF
                and body[index : index + 2] == "\\u"
                and len(body[index + 2 : index + 6]) == 4
            ):
                try:
                    low = int(body[index : index + 6][2:], 16)
                except ValueError:
                    low = -1
                if 0xDC00 <= low <= 0xDFFF:
                    out.append(chr(0x10000 + ((point - 0xD800) << 10) + (low - 0xDC00)))
                    index += 6
                    continue
            out.append(chr(point))
            continue
        mapped = _SIMPLE_ESCAPES.get(esc)
        if mapped is None:
            # Unknown escape: JSON would reject it; keep the literal char.
            out.append(esc)
        else:
            out.append(mapped)
        index += 2
    return "".join(out)


def response_partial_text(raw: Any) -> str:
    """Decoded in-flight ``text`` argument of a streaming ``response`` call.

    Native turns stream ``{"tool_name":"response","tool_args":{"text":"...`` for
    the final answer. That envelope is never user-facing, but the partial string
    inside it is exactly the answer the user is waiting for. Returns ``""``
    whenever the stream is not a ``response`` call, the ``text`` value has not
    started, or anything else goes wrong.
    """
    try:
        text = str(raw or "")
        if not text:
            return ""
        name_match = _TOOL_NAME.search(text)
        if name_match is None or name_match.group(1) != "response":
            return ""
        args_match = _ARGS_START.search(text, name_match.end())
        if args_match is None:
            return ""
        key_match = _RESPONSE_TEXT_START.search(text, args_match.end())
        if key_match is None:
            return ""
        return _decode_partial_string(text[key_match.end() :])
    except Exception:
        return ""


def native_visible_text(text: Any) -> str:
    """Public text of a native stream: the envelope and everything after it cut.

    Some models emit the Agent Zero JSON envelope even when native tools are on
    (prompt fallback, stale history, plain-text turns). That envelope is protocol
    plumbing, never something the user should read, so nothing from its start is
    shown.
    """
    value = str(text or "")
    match = _ENVELOPE_START.search(value)
    if match is not None:
        return value[: match.start()].rstrip()

    partial = _ENVELOPE_PARTIAL.search(value)
    if partial is not None:
        prefix = partial.group(1)
        if any(key.startswith(prefix) for key in _ENVELOPE_KEYS):
            return value[: partial.start()].rstrip()
    return value


def native_stream_display(raw: Any) -> str:
    """Bubble text for a native stream.

    The final answer streams as a ``response`` call's ``text`` argument, so it
    keeps growing while the turn runs; text *before* that envelope is commentary
    and freezes the moment the call starts. The live answer therefore wins, and
    commentary remains the fallback for every other tool call (and for turns with
    no envelope at all).
    """
    return response_partial_text(raw) or native_visible_text(raw)

"""Provider wrappers that carry siblings must not discard the real arguments."""

import json
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from helpers.llm_result import (
    _decode_arguments_string,
    parse_arguments,
    unwrap_envelope_arguments,
)


def test_envelope_wrapper_with_sibling_keys_is_unwrapped():
    raw = {
        "headline": "Answering",
        "tool_name": "response",
        "tool_args": {"text": "# Cache Coherence Protocols\n\nA cache line…"},
    }
    parsed = parse_arguments(raw)
    unwrapped = unwrap_envelope_arguments("response", parsed)
    assert unwrapped["text"].startswith("# Cache Coherence")
    # siblings are kept, they just do not block the unwrap
    assert unwrapped["headline"] == "Answering"


def test_nested_json_string_arguments_with_siblings():
    raw = {
        "tool_name": "code_execution_tool",
        "arguments": '{"runtime": "terminal", "code": "echo hi"}',
    }
    unwrapped = unwrap_envelope_arguments("code_execution_tool", parse_arguments(raw))
    assert unwrapped["runtime"] == "terminal" and unwrapped["code"] == "echo hi"


def test_task_tool_keeps_its_own_tool_args():
    raw = {"tool_args": {"task": "do it"}, "message": "run a subagent"}
    unwrapped = unwrap_envelope_arguments("task", parse_arguments(raw))
    assert unwrapped["tool_args"] == {"task": "do it"}


def test_mcp_arguments_dict_with_siblings_is_preserved():
    raw = {"arguments": {"query": "x"}, "session": "s1"}
    assert unwrap_envelope_arguments("mcp_tool", raw) == raw


def test_deeply_nested_envelope_is_unwrapped_to_a_fixed_point():
    """Models nest the envelope several layers deep; one pass per level is required.

    A cap of three passes stopped mid-decode, so the tool received
    ``{"tool_name": "parallel", "arguments": "<json string>"}`` and failed with
    "no valid tool request" — a wasted model round trip even though every layer
    was decodable.
    """
    real = {
        "tool_calls": [
            {
                "tool_name": "code_execution_tool",
                "tool_args": {"code": "echo one", "runtime": "terminal", "session": 0},
            }
        ]
    }

    level1 = json.dumps({"tool_args": real, "tool_name": "parallel"})
    level2 = json.dumps({"tool_args": {"arguments": level1}, "tool_name": "parallel"})
    triple = {"arguments": json.dumps({"arguments": level2})}

    quad_inner = json.dumps({"tool_args": real, "tool_name": "parallel"})
    quad = {
        "arguments": json.dumps(
            {
                "tool_args": {
                    "arguments": json.dumps(
                        {"arguments": json.dumps({"arguments": quad_inner})}
                    )
                },
                "tool_name": "parallel",
            }
        )
    }

    for label, payload in (("triple", triple), ("quadruple", quad)):
        out = unwrap_envelope_arguments("parallel", payload)
        assert isinstance(out.get("tool_calls"), list), (
            f"{label}-encoded payload stayed wrapped: {json.dumps(out)[:160]}"
        )
        assert out["tool_calls"][0]["tool_name"] == "code_execution_tool"


def test_unwrap_terminates_on_a_self_referential_payload():
    """A cyclic/identity payload must not spin: the loop is a bounded fixed point."""
    payload: dict = {"arguments": ""}
    payload["arguments"] = payload  # self-reference

    out = unwrap_envelope_arguments("x", payload)
    assert isinstance(out, dict)


def test_quoted_layer_is_peeled():
    """A quoted JSON layer ('"{\\"a\\":1}"') must decode, not stop one layer short.

    The decoder once required a leading '{', so a doubly-encoded payload whose
    first character is a quote was dropped and the tool ran with no arguments.
    """
    assert _decode_arguments_string(json.dumps(json.dumps({"a": 1}))) == {"a": 1}
    value = {"a": 1}
    for _ in range(3):
        value = json.dumps(value)
    assert _decode_arguments_string(value) == {"a": 1}
    assert unwrap_envelope_arguments("x", {"arguments": json.dumps(json.dumps({"a": 1}))}) == {"a": 1}


def test_decode_rejects_non_objects():
    assert _decode_arguments_string("not json") is None
    assert _decode_arguments_string("") is None
    assert _decode_arguments_string("[1,2]") is None


def test_plain_text_is_not_dirty_parsed():
    """A shell command / path / prose must exit on the cheap guard, not the parser.

    Every native tool call passes through unwrap_envelope_arguments; without the
    guard a non-JSON argument paid a json.loads plus a dirty-parser walk (~30 us)
    before falling through. The guard is behavioural, so pin it: these return None
    and a JSON layer still decodes.
    """
    for value in (
        "sudo systemctl restart nginx && journalctl -u nginx -n 50",
        "/home/walos/G/work/agent-zero-native/agent.py",
        "explain the caching layer in two paragraphs",
        "[1, 2, 3]",
        "42",
    ):
        assert _decode_arguments_string(value) is None, value
    assert _decode_arguments_string('{"a":1}') == {"a": 1}


def test_parse_arguments_decodes_to_fixed_point():
    """parse_arguments must decode multi-layer payloads, not stop after one pass.

    It feeds `function_calls_text`, which re-serialises into history, so a layer
    left undecoded there corrupts the recorded turn even when dispatch unwraps.
    """
    inner = {"code": "echo hi", "runtime": "terminal"}
    for depth in range(1, 7):
        value = inner
        for _ in range(depth):
            value = json.dumps(value)
        assert parse_arguments(value) == inner, f"depth {depth} not decoded"

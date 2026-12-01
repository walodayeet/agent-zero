"""Provider wrappers that carry siblings must not discard the real arguments."""

from helpers.llm_result import parse_arguments, unwrap_envelope_arguments
from tools.response import ResponseTool


def test_envelope_wrapper_with_sibling_keys_is_unwrapped():
    raw = {
        "headline": "Answering",
        "tool_name": "response",
        "tool_args": {"text": "# Cache Coherence Protocols\n\nA cache line…"},
    }
    parsed = parse_arguments(raw)
    unwrapped = unwrap_envelope_arguments("response", parsed)
    assert ResponseTool._flatten(unwrapped)["text"].startswith("# Cache Coherence")
    # siblings are kept, they just do not block the unwrap
    assert unwrapped["headline"] == "Answering"


def test_nested_json_string_arguments_with_siblings():
    raw = {"tool_name": "code_execution_tool", "arguments": '{"runtime": "terminal", "code": "echo hi"}'}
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

    Real captures (two separate turns, same model) arrived as:
      {"arguments": "{\\"tool_args\\": {\\"arguments\\": \\"{\\\\\\"tool_args...\\\\\\"}"}}
    `unwrap_envelope_arguments` capped at three passes and stopped mid-decode, so
    the tool received `{"tool_name": "parallel", "arguments": "<json string>"}`
    and failed with "no valid tool request" -- a wasted model round trip even
    though every layer was decodable.
    """
    import json

    from helpers.llm_result import unwrap_envelope_arguments

    real = {
        "tool_calls": [
            {
                "tool_name": "code_execution_tool",
                "tool_args": {"code": "echo one", "runtime": "terminal", "session": 0},
            }
        ]
    }

    # Triple-encoded: tool_args -> arguments -> (string) tool_args+tool_name.
    level1 = json.dumps({"tool_args": real, "tool_name": "parallel"})
    level2 = json.dumps({"tool_args": {"arguments": level1}, "tool_name": "parallel"})
    triple = {"arguments": json.dumps({"arguments": level2})}

    # Quadruple-encoded: adds one more tool_args/arguments pair.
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
    from helpers.llm_result import unwrap_envelope_arguments

    payload: dict = {"arguments": ""}
    payload["arguments"] = payload  # self-reference

    out = unwrap_envelope_arguments("x", payload)
    assert isinstance(out, dict)


def test_string_layers_decode_to_a_fixed_point():
    """Multi-layer string encoding must decode fully, not stop at a fixed depth.

    `parse_arguments` peels string layers. It capped at 3, and a doubly-encoded
    layer arrives as a *quoted* JSON string ('"{\\"a\\":1}"') whose first character
    is a quote, not a brace -- so a brace-only guard stopped one layer short and
    the tool ran with no arguments at all.
    """
    import json

    from helpers.llm_result import parse_arguments

    for layers in (1, 2, 3, 4, 6, 10):
        value = {"a": 1}
        for _ in range(layers):
            value = json.dumps(value)
        out = parse_arguments(value)
        assert out.get("a") == 1, f"{layers}-layer payload decoded to {out!r}"

    # A non-JSON string still surfaces as an `arguments` value, not a crash.
    assert parse_arguments("hello world") == {"arguments": "hello world"}
    # A dict passes through untouched.
    assert parse_arguments({"a": 1}) == {"a": 1}


def test_parallel_extraction_handles_deep_wrappers():
    """`_extract_tool_calls` recurses one wrapper per level; a 3-level cap failed."""
    import json

    from helpers.parallel_tools import _extract_tool_calls

    real = {
        "tool_calls": [
            {"tool_name": "code_execution_tool", "tool_args": {"code": "echo hi"}}
        ]
    }
    for depth in (1, 3, 4, 6):
        payload = real
        for _ in range(depth):
            payload = {"tool_args": json.dumps(payload)}
        found = _extract_tool_calls(payload, 0)
        assert isinstance(found, list) and found, (
            f"{depth}-deep parallel payload was not extracted"
        )


def test_brace_and_brace_less_layers_are_peeled_identically():
    """A brace-starting layer and a quoted layer must both re-loop.

    The decoder once had two branches: brace-less text `continue`d (re-looping)
    while brace text did not. That asymmetry stopped one layer short whenever a
    brace-starting layer decoded to a string that still needed peeling, so the
    tool received half-decoded arguments.
    """
    import json

    from helpers.llm_result import parse_arguments

    # Quoted (brace-less first character) chain.
    quoted = {"a": 1}
    for _ in range(5):
        quoted = json.dumps(quoted)
    assert parse_arguments(quoted) == {"a": 1}

    # Every prefix of that chain must decode the same way, brace or not.
    for cut in range(1, 6):
        value = {"a": 1}
        for _ in range(cut):
            value = json.dumps(value)
        first = value.strip()[0]
        assert parse_arguments(value) == {"a": 1}, (
            f"layer {cut} (starts with {first!r}) decoded to "
            f"{parse_arguments(value)!r}"
        )

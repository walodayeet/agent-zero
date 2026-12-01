import pytest

from helpers import extract_tools


TOOL_MESSAGE = '{"tool_name":"response","tool_args":{"text":"ok"}}'
NESTED_MESSAGE = (
    '{"tool_name":"code_execution_tool","tool_args":{"runtime":"python",'
    '"code":"def f():\\n    return {\\"a\\": [1, 2]}\\n"}}'
)


def _feed_fragments(fragments):
    scanner = extract_tools.ToolRequestScanner()
    ready_at = []
    full = ""
    for fragment in fragments:
        full += fragment
        if scanner.feed(full):
            ready_at.append(full)
    return ready_at


def _feed_prefixes(text):
    scanner = extract_tools.ToolRequestScanner()
    ready_at = [text[:index] for index in range(1, len(text) + 1) if scanner.feed(text[:index])]
    return ready_at


@pytest.mark.parametrize("message", [TOOL_MESSAGE, NESTED_MESSAGE])
def test_scanner_becomes_ready_only_once_for_a_whole_tool_request(message):
    ready = _feed_fragments(list(message))
    assert ready == [message]


def test_scanner_never_marks_plain_prose_or_partial_objects_ready():
    assert _feed_fragments(list("plain answer with no json")) == []
    assert _feed_fragments(list(TOOL_MESSAGE[:-1])) == []


def test_scanner_ignores_nested_closes_inside_arguments():
    # Each inner `}` must not trigger a parse: a completed tool request is only
    # detected once, at the end of the outer object.
    ready = _feed_prefixes(NESTED_MESSAGE)
    assert ready == [NESTED_MESSAGE]


def test_scanner_handles_trailing_whitespace_and_later_text():
    # Trailing whitespace keeps a closed object ready; appended text does not.
    assert _feed_fragments([TOOL_MESSAGE]) == [TOOL_MESSAGE]
    assert _feed_fragments(["  " + TOOL_MESSAGE + "\n"]) == ["  " + TOOL_MESSAGE + "\n"]
    assert _feed_fragments([TOOL_MESSAGE, " then more"]) == [TOOL_MESSAGE]
    assert _feed_fragments([TOOL_MESSAGE + " then more"]) == []


def test_scanner_rescans_when_the_stream_is_replaced_with_shorter_text():
    scanner = extract_tools.ToolRequestScanner()
    assert scanner.feed(TOOL_MESSAGE) is True
    assert scanner.feed("{}") is True  # shorter text restarts the scan
    assert scanner.feed("not json") is False


def test_scanner_is_a_strict_gate_for_extract_tool_request():
    samples = [
        TOOL_MESSAGE,
        NESTED_MESSAGE,
        '{"thoughts":["x"],"tool_name":"response","tool_args":{}}',
        '{"not":"a tool request"}',
        "[1,2,3]",
        "",
    ]
    for sample in samples:
        scanner = extract_tools.ToolRequestScanner()
        ready = scanner.feed(sample)
        parsed = extract_tools.extract_tool_request(sample)
        if ready:
            # ready only means "worth parsing", never "is a request"
            assert parsed is None or isinstance(parsed, dict)
        if parsed is not None:
            assert ready


def test_leading_whitespace_fragment_does_not_disable_detection():
    # Providers often open a response with a whitespace-only token; deciding
    # "not a tool request" from it would disable early-stop for the whole turn.
    ready = _feed_fragments(["\n", " ", TOOL_MESSAGE])
    assert ready == ["\n " + TOOL_MESSAGE]
    ready = _feed_fragments(["  ", "\n  "])
    assert ready == []


@pytest.mark.parametrize("message", [TOOL_MESSAGE, NESTED_MESSAGE])
def test_every_prefix_that_parses_as_a_request_is_gated_ready(message):
    """No false negatives: a prefix extract accepts must also pass the gate."""
    scanner = extract_tools.ToolRequestScanner()
    accepted = []
    for index in range(1, len(message) + 1):
        prefix = message[:index]
        ready = scanner.feed(prefix)
        parsed = extract_tools.extract_tool_request(prefix)
        if parsed is not None:
            accepted.append(prefix)
            assert ready, f"gate missed an accepted prefix at {index}"
    assert accepted == [message]

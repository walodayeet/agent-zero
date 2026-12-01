"""Native tool-call preview labels (live "Using tool" step while args stream)."""

from helpers.native_preview import response_partial_text, tool_preview_state


def test_plain_answer_text_is_not_a_preview():
    assert tool_preview_state("") is None
    assert tool_preview_state("Hello there, I am answering.") is None
    assert tool_preview_state('{"thoughts": ["x"]}') is None


def test_partial_envelope_reports_the_tool_and_step():
    state = tool_preview_state('{"tool_name":"web_search","tool_args":{"query":"agent zero')
    assert state is not None
    assert state["tool_name"] == "web_search"
    assert state["step"] == "Using web_search..."
    assert state["tool_args_preview"].startswith('{"query"')


def test_python_code_progress_shows_written_size():
    state = tool_preview_state(
        '{"tool_name":"code_execution_tool","tool_args":{"runtime":"python","code":"import os\\nprint(1)'
    )
    assert state is not None
    assert state["step"].startswith("Writing Python code... (")
    assert state["tool_name"] == "code_execution_tool"


def test_parallel_envelope_counts_the_calls():
    state = tool_preview_state(
        '{"tool_name":"parallel_tool_calls","tool_args":{"calls":['
        '{"tool_name":"a"},{"tool_name":"b"},{"tool_name":"c"}]}}'
    )
    assert state is not None
    assert state["step"] == "Starting 3 tools..."


def test_stream_display_prefers_the_live_answer_over_static_commentary():
    """Once the final response call starts, its growing text beats the preamble."""
    from helpers.native_preview import native_stream_display, native_visible_text

    streamed = (
        'Let me answer that. '
        '{"tool_name":"response","tool_args":{"text":"1\\n2\\n3'
    )
    assert native_visible_text(streamed) == "Let me answer that."
    assert response_partial_text(streamed) == "1\n2\n3"
    assert native_stream_display(streamed) == "1\n2\n3"


def test_stream_display_keeps_commentary_for_other_tool_calls():
    from helpers.native_preview import native_stream_display

    checking = (
        'Checking the host. '
        '{"tool_name":"code_execution_tool","tool_args":{"runtime":"terminal","code":"uname -a'
    )
    assert native_stream_display(checking) == "Checking the host."


def test_stream_display_is_empty_without_public_text():
    from helpers.native_preview import native_stream_display

    assert native_stream_display("") == ""
    assert native_stream_display(None) == ""
    assert native_stream_display('{"tool_name":"response","tool_args":{') == ""
# --- streaming final answer (`response` call) -------------------------------


def test_response_text_is_extracted_while_still_streaming():
    assert (
        response_partial_text('{"tool_name":"response","tool_args":{"text":"Hel')
        == "Hel"
    )
    assert (
        response_partial_text(
            '{"tool_name":"response","tool_args":{"text":"Hello\\nworld"}}'
        )
        == "Hello\nworld"
    )


def test_response_text_decodes_escapes():
    base = '{"tool_name":"response","tool_args":{"text":"'
    assert response_partial_text(base + 'a\\"b"}}') == 'a"b'
    assert response_partial_text(base + "a\\\\b" + '"}}') == "a\\b"
    assert response_partial_text(base + "a\\nb" + '"}}') == "a\nb"
    assert response_partial_text(base + "a\\tb" + '"}}') == "a\tb"
    assert response_partial_text(base + "caf\\u00e9" + '"}}') == "café"
    assert response_partial_text(base + "s\\/t" + '"}}') == "s/t"


def test_truncated_escape_returns_decoded_prefix_without_raising():
    base = '{"tool_name":"response","tool_args":{"text":"Hel'
    assert response_partial_text(base + "\\") == "Hel"
    assert response_partial_text(base + "lo\\nwor\\u00") == "Hello\nwor"
    assert response_partial_text(base + 'lo\\"wor') == 'Hello"wor'


def test_non_response_and_unstarted_envelopes_yield_nothing():
    assert (
        response_partial_text(
            '{"tool_name":"code_execution_tool","tool_args":{"runtime":"python","code":"print(1)'
        )
        == ""
    )
    assert response_partial_text('{"tool_name":"response","tool_args":{') == ""
    assert response_partial_text('{"tool_name":"response","tool_args":{"text":') == ""
    assert response_partial_text('{"tool_name":"response","tool_args":{"thoughts":"x"') == ""


def test_plain_text_and_empty_input_yield_nothing():
    assert response_partial_text("") == ""
    assert response_partial_text(None) == ""
    assert response_partial_text("Hello there, I am answering.") == ""
    assert response_partial_text('{"thoughts": ["x"]}') == ""
    # The raw envelope must never leak into the bubble.
    assert response_partial_text('{"tool_name":"response","tool_args":{"text":"Hi') == "Hi"


# --- the fallback that recovers an empty `response` call ---------------------


def test_empty_response_call_prefers_the_answer_preview_over_the_preamble():
    from types import SimpleNamespace as NS

    from tools.response import ResponseTool

    tool = object.__new__(ResponseTool)
    tool.loop_data = NS(
        params_temporary={
            "_native_answer_preview": "the answer so far",
            "_native_commentary": "Let me check that.",
        }
    )
    assert tool._fallback_text() == "the answer so far"

    tool.loop_data = NS(params_temporary={"_native_commentary": "Only commentary."})
    assert tool._fallback_text() == "Only commentary."

"""Plain-text answers that arrive as an A0 JSON envelope must not become raw JSON."""
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent import Agent


def test_envelope_text_wins_over_thoughts():
    message = (
        '{"thoughts":["thinking"],"headline":"Answer",'
        '"tool_name":"response","tool_args":{"text":"## Final\\n\\n**bold** answer"}}'
    )
    assert Agent._envelope_answer_text(message) == "## Final\n\n**bold** answer"


def test_thoughts_only_envelope_joins_visible_parts():
    message = '{"thoughts":["::: anchor Commentary...","Hi! What can I do for you?"]}'
    assert Agent._envelope_answer_text(message) == "::: anchor Commentary...\n\nHi! What can I do for you?"


def test_plain_markdown_is_left_alone():
    assert Agent._envelope_answer_text("## Heading\n\n- a\n- b") == ""


def test_nested_tool_args_string_is_unwrapped():
    message = '{"tool_name":"response","tool_args":"{\\"text\\":\\"hi there\\"}"}'
    assert Agent._envelope_answer_text(message) == "hi there"

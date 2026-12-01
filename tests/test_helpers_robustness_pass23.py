"""Regression tests for helpers robustness:
1. helpers/strings.py truncate_text with length=0 and at_end=False.
2. helpers/strings.py truncate_text_by_ratio with end_len=0.
3. helpers/strings.py format_key with non-string and empty keys.
4. helpers/strings.py dict_to_text with non-dict input.
5. helpers/strings.py calculate_valid_match_lengths with mixed str/bytes and empty ignore_patterns.
6. helpers/messages.py truncate_text with threshold <= placeholder length.
7. helpers/tokens.py trim_to_tokens with empty text, negative max_tokens, and zero tokens.
8. helpers/dirty_json.py try_parse and parse with None, dict, and invalid numbers.
9. helpers/tool.py nice_key with empty or non-string keys.
10. helpers/vector_db.py delete_documents_by_ids when metadata lacks 'id'.
11. helpers/kvp.py get_persistent and remove_persistent with invalid keys.
"""

import pytest
from unittest.mock import MagicMock


def test_strings_truncate_text_length_zero():
    from helpers.strings import truncate_text
    assert truncate_text("hello world", 0, at_end=True) == "..."
    assert truncate_text("hello world", 0, at_end=False) == "..."
    assert truncate_text("hello world", -5, at_end=False) == "..."
    assert truncate_text("hello", 10) == "hello"


def test_strings_truncate_text_by_ratio_edges():
    from helpers.strings import truncate_text_by_ratio
    res = truncate_text_by_ratio("abcdefghijklmnopqrst", 4, replacement="...", ratio=0.9)
    assert len(res) <= 4
    assert "..." in res

    res_zero = truncate_text_by_ratio("abcdefghijklmnopqrst", 0)
    assert res_zero == "abcdefghijklmnopqrst"


def test_strings_format_key_and_dict_to_text():
    from helpers.strings import format_key, dict_to_text
    assert format_key("") == ""
    assert format_key(None) == ""
    assert format_key(123) == "123"
    assert format_key("camelCase") == "Camel Case"
    assert format_key("snake_case_name") == "Snake Case Name"

    assert dict_to_text(None) == ""
    assert dict_to_text("already string") == "already string"
    assert "Key Name:" in dict_to_text({"key_name": "value"})


def test_calculate_valid_match_lengths_default_patterns():
    from helpers.strings import calculate_valid_match_lengths
    # Calling twice should not share or mutate pattern list
    i1, j1 = calculate_valid_match_lengths("abc", "abc")
    assert i1 == 3 and j1 == 3
    # Passing byte string with str ignore patterns should not raise TypeError
    i2, j2 = calculate_valid_match_lengths(b"abc", b"abc", ignore_patterns=["test"])
    assert i2 == 3 and j2 == 3


def test_messages_truncate_text_small_threshold():
    from helpers.messages import truncate_text
    mock_agent = MagicMock()
    mock_agent.read_prompt.return_value = "...."

    # Threshold 4 == len(placeholder) -> must not produce output[-0:] expansion
    res4 = truncate_text(mock_agent, "abcdefghijklmnopqrst", threshold=4)
    assert res4 == "...."

    # Threshold 2 < len(placeholder) -> must slice placeholder
    res2 = truncate_text(mock_agent, "abcdefghijklmnopqrst", threshold=2)
    assert res2 == ".."


def test_tokens_trim_to_tokens_robustness():
    from helpers.tokens import trim_to_tokens
    # Empty string with negative max_tokens must not raise ZeroDivisionError
    assert trim_to_tokens("", -1, "start") == ""
    assert trim_to_tokens("hello", 0, "start") == "..."
    assert trim_to_tokens("hello", -5, "end") == "..."
    # Valid truncation
    trimmed = trim_to_tokens("hello world from test", 2, "start")
    assert trimmed.endswith("...")


def test_dirty_json_robustness():
    from helpers.dirty_json import try_parse, parse
    assert try_parse(None) is None
    assert try_parse({"already": "parsed"}) == {"already": "parsed"}
    assert try_parse(42) == 42
    assert parse(None) is None
    assert parse(100) == 100
    # Incomplete number should parse cleanly as string without ValueError
    res = parse('{"key": - }')
    assert res == {"key": "-"}


def test_tool_nice_key_robustness():
    from helpers.tool import Tool
    mock_agent = MagicMock()
    tool = Tool(mock_agent, "test_tool", None, {}, "", None)
    assert tool.nice_key("") == ""
    assert tool.nice_key(None) == ""
    assert tool.nice_key("my_arg_name") == "My arg name"


@pytest.mark.asyncio
async def test_vector_db_delete_without_id_metadata():
    from unittest.mock import AsyncMock
    from helpers.vector_db import VectorDB
    mock_agent = MagicMock()
    mock_agent.get_embedding_model.return_value = MagicMock()
    vdb = VectorDB(mock_agent, cache=False)
    vdb.db = MagicMock()

    doc_with_id = MagicMock()
    doc_with_id.metadata = {"id": "doc-1"}
    doc_without_id = MagicMock()
    doc_without_id.metadata = {"other": "val"}

    vdb.db.aget_by_ids = AsyncMock(return_value=[doc_with_id, doc_without_id])
    vdb.db.adelete = AsyncMock()

    # Must safely delete doc-1 without KeyError on doc_without_id
    deleted = await vdb.delete_documents_by_ids(["doc-1", "doc-2"])
    assert len(deleted) == 2
    vdb.db.adelete.assert_called_once_with(ids=["doc-1"])


def test_kvp_persistent_invalid_keys():
    from helpers import kvp
    assert kvp.get_persistent("", default="fallback") == "fallback"
    assert kvp.get_persistent("bad/key/path", default="fallback") == "fallback"
    # remove_persistent on bad key should not raise ValueError
    kvp.remove_persistent("")
    kvp.remove_persistent("bad/key/path")

"""A `{}` answer is not an answer.

Observed live: the model sent ``{"text": "{}"}`` and the chat rendered a lone
``{}`` bubble as the final reply (chat skWO3Bu3, row 133). A non-empty string is
not proof of content.
"""

import pytest

from helpers.errors import RepairableException
from helpers.tool import Response


def test_empty_containers_are_not_answers() -> None:
    from tools.response import ResponseTool

    assert ResponseTool._is_empty_container("{}") is True
    assert ResponseTool._is_empty_container(" [] ") is True
    assert ResponseTool._is_empty_container('{"a": 1}') is False
    assert ResponseTool._is_empty_container("[1]") is False
    assert ResponseTool._is_empty_container("hello") is False
    assert ResponseTool._is_empty_container("") is False


@pytest.mark.asyncio
async def test_empty_container_answer_falls_back_to_the_streamed_preview() -> None:
    from types import SimpleNamespace

    from tools.response import ResponseTool

    tool = object.__new__(ResponseTool)
    tool.args = {"text": "{}"}
    tool.message = '{"tool_name":"response","tool_args":{"text":"{}"}}'
    tool.loop_data = SimpleNamespace(
        params_temporary={"_native_answer_preview": "the real streamed answer"}
    )

    response = await tool.execute()

    assert isinstance(response, Response)
    assert response.message == "the real streamed answer"
    assert response.break_loop is True


@pytest.mark.asyncio
async def test_empty_container_with_nothing_streamed_is_repairable() -> None:
    from types import SimpleNamespace

    from tools.response import ResponseTool

    tool = object.__new__(ResponseTool)
    tool.args = {"text": "{}"}
    tool.message = '{"tool_name":"response","tool_args":{"text":"{}"}}'
    tool.loop_data = SimpleNamespace(params_temporary={})

    with pytest.raises(RepairableException):
        await tool.execute()


def test_other_placeholders_are_not_answers() -> None:
    from tools.response import ResponseTool

    for value in ('""', "null", "None", "''", "[]"):
        assert ResponseTool._is_empty_container(value) is True, value


@pytest.mark.asyncio
async def test_truncated_envelope_without_text_falls_back_to_the_preview() -> None:
    """`{"tool_args": {}}` carries no text key at all — still not an answer."""
    from types import SimpleNamespace

    from tools.response import ResponseTool

    tool = object.__new__(ResponseTool)
    tool.args = {}
    tool.message = '{"tool_name":"response","tool_args":{}}'
    tool.loop_data = SimpleNamespace(
        params_temporary={"_native_answer_preview": "streamed answer survives"}
    )

    response = await tool.execute()

    assert response.message == "streamed answer survives"
    assert response.break_loop is True

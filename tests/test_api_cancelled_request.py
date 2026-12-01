"""A stopped turn must not print an API traceback in the journal."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from helpers.api import ApiHandler


class _Cancelled(ApiHandler):
    async def process(self, input, request):
        raise asyncio.CancelledError


@pytest.mark.asyncio
async def test_cancelled_request_returns_499_not_a_traceback():
    handler = _Cancelled(SimpleNamespace(), None)
    request = SimpleNamespace(is_json=False, method="POST", path="/api/message")

    response = await handler.handle_request(request)

    assert response.status_code == 499
    assert json.loads(response.get_data(as_text=True)) == {"message": "Stopped."}

import asyncio
import os
from types import SimpleNamespace

import pytest

from plugins._document_query.helpers.fetch import fetch_public_resource
from plugins._document_query.helpers.query_handler import DocumentQueryTool


def test_bounded_local_file_rejects_oversize_and_fifo(tmp_path):
    path = tmp_path / 'large.txt'
    path.write_bytes(b'12345')
    async def check():
        assert (await fetch_public_resource(str(path), max_local_bytes=5)).content == b'12345'
        with pytest.raises(ValueError, match='input limit'):
            await fetch_public_resource(str(path), max_local_bytes=4)
        fifo = tmp_path / 'pipe.txt'
        os.mkfifo(fifo)
        with pytest.raises(ValueError, match='regular file'):
            await asyncio.wait_for(fetch_public_resource(str(fifo), max_local_bytes=5), 2)
    asyncio.run(check())


def test_native_batch_limit_before_helper(monkeypatch):
    from plugins._document_query.helpers import query_handler
    monkeypatch.setattr(query_handler, 'use_native_document_worker', lambda: True)
    def forbidden(*args, **kwargs):
        raise AssertionError('helper must not be created')
    monkeypatch.setattr(query_handler, 'DocumentQueryHelper', forbidden)
    tool = object.__new__(DocumentQueryTool)
    tool.agent = SimpleNamespace(read_prompt=lambda name, **kw: str(kw['error']))
    result = asyncio.run(tool.execute(document=['a'] * 5))
    assert 'up to 4' in result.message

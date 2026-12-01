"""log_tail's cursor must match the page it returns, or clients skip history."""

from types import SimpleNamespace

from plugins._a0_connector.helpers.event_bridge import get_context_log_entries


def test_limited_read_returns_the_page_cursor(monkeypatch):
    from agent import AgentContext

    entries = [{"type": "info", "content": f"entry {i}", "no": i} for i in range(0, 25)]
    log = SimpleNamespace(
        item_count=len(entries),
        # Item-space reader: start_no / limit, end = last no + 1 (Log.items contract).
        items=lambda start_no=0, limit=0: SimpleNamespace(
            items=(entries[start_no:start_no + limit] if limit else entries[start_no:]),
            start=start_no,
            end=(
                entries[start_no:start_no + limit][-1]["no"] + 1
                if limit and entries[start_no:start_no + limit]
                else (entries[start_no:][-1]["no"] + 1 if entries[start_no:] else start_no)
            ),
        ),
    )
    context = SimpleNamespace(id="cursor-ctx", log=log)
    monkeypatch.setattr(AgentContext, "get", classmethod(lambda cls, cid: context))

    events, cursor = get_context_log_entries("cursor-ctx", after=0, limit=10)
    assert len(events) == 10
    assert cursor == 10, "cursor must point at the end of this page, not the log end"

    events2, cursor2 = get_context_log_entries("cursor-ctx", after=cursor, limit=10)
    assert len(events2) == 10 and cursor2 == 20
    assert {e["sequence"] for e in events}.isdisjoint({e["sequence"] for e in events2})


import pytest


@pytest.mark.asyncio
async def test_log_tail_reports_has_more_against_the_log_end(monkeypatch):
    from plugins._a0_connector.helpers import event_bridge
    from plugins._a0_connector.api.v1.log_tail import LogTail

    entries = [{"sequence": i, "event": "info", "data": {}} for i in range(1, 26)]

    def fake_read(context_id, after=0, limit=None):
        page = entries[after:after + limit] if limit else entries[after:]
        return page, after + len(page)

    monkeypatch.setattr(event_bridge, "get_context_log_entries", fake_read)
    monkeypatch.setattr(event_bridge, "get_context_log_entry_count", lambda cid: len(entries))

    handler = LogTail(None, None)
    first = await handler.process({"context_id": "c", "after": 0, "limit": 10}, None)
    last = await handler.process({"context_id": "c", "after": 20, "limit": 10}, None)

    assert first["has_more"] is True and first["last_sequence"] == 10
    assert last["has_more"] is False and last["last_sequence"] == 25
    assert len(last["events"]) == 5

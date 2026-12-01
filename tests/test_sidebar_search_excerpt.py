"""Sidebar search: excerpt highlighting and mixed-offset ordering.

Two defects: `_excerpt` early-returned an unmatched snippet whenever the query was
not a literal substring of the source (markdown markup can split it, e.g. `**too**l`
contains "tool" only after stripping), so a matched row rendered with nothing
highlighted. And `search_contexts` had a dead title branch (`id` builtin instead of
`ctxid`, plus mutually exclusive conditions).
"""

from usr.plugins.a0_nested_projects.helpers import search


def _highlighted(parts: list[dict]) -> str:
    return "".join(part["text"] for part in parts if part["match"])


def test_query_split_by_markup_still_highlights():
    parts = search._excerpt("**too**l", "tool")
    assert _highlighted(parts) == "tool"


def test_plain_match_highlights_the_query():
    parts = search._excerpt("plain needle here", "needle")
    assert _highlighted(parts) == "needle"


def test_non_match_has_no_highlight():
    parts = search._excerpt("abc", "zzz")
    assert _highlighted(parts) == ""


class _Entry:
    def __init__(self, content):
        self.content = content


class _Log:
    def __init__(self, texts):
        self.logs = [_Entry(text) for text in texts]


class _Context:
    def __init__(self, ctxid, name, texts):
        self.id = ctxid
        self.name = name
        self.log = _Log(texts)


def test_resident_chat_without_index_entry_is_title_matched():
    context = _Context("r1", "Hello world", ["unrelated body"])
    # `names` is empty: the chat was created before its index row was written.
    matches = search.search_contexts("hello", [context], {}, {})
    assert [(m["id"], m["title"]) for m in matches] == [("r1", True)]


def test_body_text_is_searched_when_the_title_does_not_match():
    context = _Context("r2", "Other", ["a needle here"])
    matches = search.search_contexts("needle", [context], {}, {})
    assert [(m["id"], m["title"]) for m in matches] == [("r2", False)]
    assert _highlighted(matches[0]["parts"]) == "needle"


def test_no_match_returns_nothing():
    context = _Context("r3", "Other", ["text"])
    assert search.search_contexts("zzz", [context], {}, {}) == []

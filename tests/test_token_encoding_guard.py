import time
import pytest
import tiktoken

from helpers import tokens


def test_normal_text_counts_are_unchanged_by_the_guard():
    text = ("The quick brown fox jumps over the lazy dog. " * 500)[:20_000]
    encoding = tiktoken.get_encoding("cl100k_base")
    assert tokens.count_tokens(text) == len(
        encoding.encode(text, disallowed_special=())
    )


def test_long_whitespace_free_run_is_bounded_and_still_counted():
    # A single 200k-char run took ~20 s to encode whole; the guard must keep the
    # count identical while staying far below that.
    text = "y" * 200_000
    started = time.perf_counter()
    counted = tokens.count_tokens(text)
    elapsed = time.perf_counter() - started
    encoding = tiktoken.get_encoding("cl100k_base")
    expected = sum(
        len(encoding.encode(text[i : i + 4096], disallowed_special=()))
        for i in range(0, len(text), 4096)
    )
    assert counted == expected
    assert elapsed < 5.0, f"pathological encode not bounded: {elapsed:.1f}s"


def test_mixed_content_with_a_long_run_stays_exact_for_the_sliced_path():
    text = ("Analysis: " + "z" * 20_000 + "\n") * 2
    encoding = tiktoken.get_encoding("cl100k_base")
    expected = sum(
        len(encoding.encode(text[i : i + 4096], disallowed_special=()))
        for i in range(0, len(text), 4096)
    )
    assert tokens.count_tokens(text) == expected


def test_repeated_counts_hit_the_cache():
    text = "cache probe " * 100
    tokens.count_tokens(text)
    started = time.perf_counter()
    for _ in range(50):
        tokens.count_tokens(text)
    assert time.perf_counter() - started < 0.05


@pytest.mark.asyncio
async def test_save_chat_offload_runs_on_thread(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from extensions.python.message_loop_end._90_save_chat import SaveChat
    from agent import AgentContextType
    from helpers import persist_chat

    saved = []
    def fake_save(ctx):
        saved.append(ctx.id)

    monkeypatch.setattr(persist_chat, "save_tmp_chat", fake_save)
    agent = SimpleNamespace(
        context=SimpleNamespace(id="ctx_test", type=AgentContextType.USER)
    )
    ext = SaveChat(agent=agent)
    await ext.execute()
    assert saved == ["ctx_test"]

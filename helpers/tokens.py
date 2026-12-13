import hashlib
import re
from typing import Literal
import tiktoken

APPROX_BUFFER = 1.1
# The tail rule is chosen by cost, not by a tuned size: encoding both differing
# tails is cheaper than encoding the whole prompt whenever
# `len(tail_old) + len(tail_new) < len(full_text)`, which holds for every real turn.


def _shared_prefix_len(a: str, b: str) -> int:
    """Length of the common prefix of `a` and `b`, in C-speed slices.

    A character-at-a-time walk over a 296 KB prompt cost 94 ms of self time per
    build (profiled). Slicing in 4 KB blocks makes the comparison a memcmp; only the
    final partial block is walked in Python, and the byte loop also absorbs any
    chunk-size off-by-one, so the chunk size is a pure performance knob.
    """
    limit = min(len(a), len(b))
    shared = 0
    step = 4096
    while shared + step <= limit and a[shared : shared + step] == b[shared : shared + step]:
        shared += step
    while shared < limit and a[shared] == b[shared]:
        shared += 1
    return shared
TRIM_BUFFER = 0.8
EMBEDDED_IMAGE_DATA_PLACEHOLDER = "[embedded image data omitted from token estimate]"
_EMBEDDED_IMAGE_DATA_URL_PATTERN = re.compile(
    r"data:(image/[A-Za-z0-9.+-]+(?:;[A-Za-z0-9.+-]+=[A-Za-z0-9.+/=_-]+)*);base64,[A-Za-z0-9+/=_-]+"
)
_TOKEN_COUNT_CACHE: dict[tuple[bytes, bytes], int] = {}
_TOKEN_COUNT_CACHE_LIMIT = 256
# cl100k encoding cost explodes on very long whitespace-free runs (a 354k-char
# run of one character took 65 s, blocking the agent event loop). Encode such
# texts in bounded slices instead: identical counts for low-entropy runs and a
# worst case under a second.
_LONG_RUN_PATTERN = re.compile(r"\S{4096,}")
_ENCODE_SLICE_CHARS = 4096


def _encode_count(encoding, text: str) -> int:
    if _LONG_RUN_PATTERN.search(text) is None:
        return len(encoding.encode(text, disallowed_special=()))
    return sum(
        len(encoding.encode(text[start : start + _ENCODE_SLICE_CHARS], disallowed_special=()))
        for start in range(0, len(text), _ENCODE_SLICE_CHARS)
    )


def count_tokens(text: str, encoding_name="cl100k_base") -> int:
    if not text:
        return 0

    # Prompt builds re-count the same large texts; hashing is far cheaper than encoding.
    key = (
        encoding_name.encode("ascii", "ignore"),
        hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest(),
    )
    cached = _TOKEN_COUNT_CACHE.get(key)
    if cached is not None:
        return cached

    # Get the encoding
    encoding = tiktoken.get_encoding(encoding_name)

    token_count = _encode_count(encoding, text)

    if len(_TOKEN_COUNT_CACHE) >= _TOKEN_COUNT_CACHE_LIMIT:
        _TOKEN_COUNT_CACHE.clear()
    _TOKEN_COUNT_CACHE[key] = token_count

    return token_count


def approximate_tokens(
    text: str,
) -> int:
    return int(count_tokens(text) * APPROX_BUFFER)


def sanitize_embedded_image_data_urls(text: str) -> str:
    if not text:
        return text

    return _EMBEDDED_IMAGE_DATA_URL_PATTERN.sub(
        f"data:\\1;base64,{EMBEDDED_IMAGE_DATA_PLACEHOLDER}",
        text,
    )


def prompt_token_count(
    previous: "tuple[str, int] | None", full_text: str
) -> "tuple[int, int]":
    """Buffered token count for a rendered prompt, reusing `previous`.

    Returns `(buffered_tokens, raw_tokens)`; the caller stores `raw_tokens` as the
    base for the next call. Kept pure and shared so the test drives the SAME code
    the agent runs -- a re-implemented copy in a test is how two accounting bugs
    (+2,765 and +6,083 tokens) once shipped past green runs.

    The previous prompt is normally a prefix of this one: measured 283,959 of
    296,341 chars shared, so encoding only the appended tail takes ~5 ms against
    ~86 ms for the whole text. Incremental reuse is allowed ONLY for a pure append,
    because in every other shape the previous count covers characters that changed:

    - equal text: the previous count already covers it, no encode at all;
    - previous is an exact prefix and the text grew: encode the tail and add;
    - a SMALL edited middle with an identical prefix and suffix: subtract the old
      middle's tokens and add the new middle's. This is the common production case
      and the reason it matters: the rendered prompt embeds a UTC timestamp, so
      consecutive turns differ by ONE digit ("3 UTC" -> "4 UTC") with 283,960 chars
      of prefix and 12,382 of suffix in common. Without this branch a 1-character
      edit forced a full encode of 296 KB -- measured 185 ms, every turn;
    - anything else: full encode.

    All incremental paths are additive to within a few tokens -- a BPE merge can
    straddle the cut and both sides of it are re-encoded -- so callers must not
    assume exactness. Measured: **0** across 18 real growing turns and 12 corpus
    builds; up to 2 on synthetic append/shrink cases. The error does not compound
    across turns: prefix and suffix are byte-identical, so only the small tail
    changes and each call carries the same boundary offset forward (a random walk of
    about +-1-2 per edit, ~30 on an 82,000 total after 1,000 turns -- irrelevant to a
    compaction threshold). Tests assert <= 2.
    """
    if previous:
        prev_text, prev_tokens = previous
        shared = _shared_prefix_len(prev_text, full_text)
        tail_old = prev_text[shared:]
        tail_new = full_text[shared:]
        if not tail_old and not tail_new:
            raw_tokens = prev_tokens
        elif len(tail_old) + len(tail_new) < len(full_text):
            # ONE rule covers all three real shapes: a pure append (tail_old empty),
            # the per-turn timestamp edit (both tails are the clock + extras block,
            # ~12 KB), and a shrink (tail_new empty). The condition is a provable
            # cost bound rather than a tuned threshold: the two tails together are
            # fewer characters than the whole prompt, so encoding them is always
            # cheaper. Measured: ~8 ms vs 185 ms for a 296 KB prompt. A prompt whose
            # shared prefix is tiny (wholly different texts) falls back.
            raw_tokens = (
                prev_tokens
                - count_tokens(sanitize_embedded_image_data_urls(tail_old))
                + count_tokens(sanitize_embedded_image_data_urls(tail_new))
            )
        else:
            raw_tokens = count_tokens(sanitize_embedded_image_data_urls(full_text))
    else:
        raw_tokens = count_tokens(sanitize_embedded_image_data_urls(full_text))
    return int(raw_tokens * APPROX_BUFFER), raw_tokens


def approximate_prompt_tokens(text: str) -> int:
    return approximate_tokens(sanitize_embedded_image_data_urls(text))


def trim_to_tokens(
    text: str,
    max_tokens: int,
    direction: Literal["start", "end"],
    ellipsis: str = "...",
) -> str:
    if not text:
        return text
    if max_tokens <= 0:
        return ellipsis

    chars = len(text)
    tokens = count_tokens(text)

    if tokens <= max_tokens or tokens == 0:
        return text

    approx_chars = max(0, int(chars * (max_tokens / tokens) * TRIM_BUFFER))

    if direction == "start":
        return text[:approx_chars] + ellipsis
    return ellipsis + (text[chars - approx_chars : chars] if approx_chars > 0 else "")

# images.py DOX

## Purpose

- Own the `images.py` helper module.
- This module resolves, compresses, and serializes image references for model inputs.
- Keep this file-level DOX profile synchronized with `images.py` because this directory is intentionally flat.

## Ownership

- `images.py` owns the runtime implementation.
- `images.py.dox.md` owns durable notes about responsibilities, contracts, side effects, and verification for that implementation.
- Top-level functions:
- `prepare_content(content: Any) -> Any`
- `is_local_ref(url: str) -> bool`
- `to_data_url(url: str) -> str`
- `resolve_ref(url: str) -> Path`
- `compress_image(image_data: bytes, max_pixels: int=..., quality: int=...) -> bytes`: Compress an image by scaling it down and converting to JPEG with quality settings.
- `shrink_image_bytes(data: bytes, mime_type: str, *, max_pixels: int|None=None, quality: int|None=None) -> tuple[bytes, str]|None`: Model-transport shrink step used by `to_data_url`. Returns `(jpeg_bytes, "image/jpeg")`, or `None` to keep the original bytes (already small, or decode/encode failed).
- `_encode_data_url(raw: bytes, mime_type: str) -> str`: Builds the `data:` URL from the shrunk bytes and the MIME of those bytes.

## Constants (image transport budget)

- `MAX_IMAGE_PIXELS = 1_000_000`: pixel cap for a shrunk image. Measured: a 1290x2796 phone screenshot keeps price/title text readable at 1 MP (identical extracted prices vs full resolution) while cutting the request 4-10x. 0.5 MP also preserved the digits but spent the token budget on reasoning, so 1 MP is the floor.
- `MAX_IMAGE_JPEG_QUALITY = 85`: preserves glyph edges; lower settings smear small text.
- `SHRINK_SKIP_BYTES = 96 * 1024`: files at or below this are shipped untouched, so icons and small diagrams are not recompressed.
- `DATA_URL_CACHE_LIMIT = 64` with `_DATA_URL_CACHE: dict[(path, mtime_ns, size) -> data_url]`: `to_data_url` runs on every message of every request, and encoding one phone screenshot is ~300 ms (905 ms for 8 cold, 0.4 ms warm).

## Runtime Contracts

- Helper modules own reusable framework APIs and must preserve public callers unless all callers, tests, and docs are updated together.
- Update this file whenever public functions, classes, persistence behavior, path/security assumptions, side effects, or cross-module contracts change.
- Observed side-effect areas: filesystem reads, network calls, settings/state persistence.
- `prepare_content` runs from `models.py:502` and `helpers/litellm_transport.py:1218,2463` on every message of every request, so a regression here taxes every turn in a chat that ever loaded an image. It mutates nothing on disk; the shrink is computed per request and memoized in process.
- Latency contract: this decides how many bytes each model call uploads. Measured on the live gateway with 6 phone screenshots: native PNG 6.69 MB -> 12.89 s TTFT; JPEG q85 @1 MP 0.98 MB -> 3.7-7.8 s. Same `prompt_tokens` and `image_tokens` in both arms, so the difference is bytes, not tokens.
- Imported dependency areas include: `PIL`, `base64`, `io`, `math`, `mimetypes`, `pathlib`, `typing`, `urllib.parse`.

## Key Concepts

- Important called helpers/classes observed in the source: `url.lower`, `lowered.startswith`, `resolve_ref`, `base64.b64encode.decode`, `Path.expanduser`, `raw_path.startswith`, `FileNotFoundError`, `io.BytesIO`, `img.save`, `output.getvalue`, `prepare_content`, `url.startswith`, `mimetypes.guess_type`, `ValueError`, `url.lower.startswith`, `unquote`, `seen.add`, `math.sqrt`, `img.resize`, `img.convert`.
- Keep request/response, tool, or helper semantics documented here at the same time as source changes.

## Work Guidance

- Preserve public helper APIs used by core code and plugins unless every caller is updated.
- Keep path, auth, secret, persistence, network, and subprocess behavior explicit and bounded.
- Prefer adding cohesive helper functions here only when behavior is reused across modules.

## Verification

- Run targeted tests for changed helper behavior; run security regressions for auth, filesystem, WebSocket, tunnel, upload, or secret-handling helpers.
- Image transport: `pytest tests/test_image_transport_shrink.py` (shrink, JPEG MIME from compressed bytes, small-file skip, memoization, corrupt-file fallback). Two of those tests fail if the shrink step is removed, so keep them green.
- Fidelity check before changing `MAX_IMAGE_PIXELS`: send one real screenshot at full and shrunk resolution, ask for printed prices/model codes, and diff the extracted numbers. Compare at full `max_tokens`; a starved budget produces an empty answer that looks like a fidelity failure.
- Related tests observed by source search:
  - `tests/test_browser_agent_regressions.py`
  - `tests/test_image_get_security.py`
  - `tests/test_vision_load_image_refs.py`

## Child DOX Index

No child DOX files.

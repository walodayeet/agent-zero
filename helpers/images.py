import base64
import io
import math
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from PIL import Image

# Model-transport budget for images inlined as base64 on every request.
# 1 MP keeps phone-screenshot text readable while cutting a 1290x2796 PNG from
# ~1 MB to ~120 KB; q85 preserves glyph edges that lower settings smear.
MAX_IMAGE_PIXELS = 1_000_000
MAX_IMAGE_JPEG_QUALITY = 85
# Below this size a file is already cheap to ship, so re-encoding only risks
# degrading small diagrams and icons for no latency win.
SHRINK_SKIP_BYTES = 96 * 1024

# path+mtime+size -> finished data URL. Encoding is the expensive part, and the
# same image appears in every request of a turn.
_DATA_URL_CACHE: dict[tuple[str, int, int], str] = {}
DATA_URL_CACHE_LIMIT = 64


def prepare_content(content: Any) -> Any:
    if isinstance(content, list):
        return [prepare_content(item) for item in content]
    if not isinstance(content, dict):
        return content

    if content.get("type") == "image_url":
        image_url = content.get("image_url")
        if isinstance(image_url, dict):
            url = str(image_url.get("url", "") or "").strip()
            if is_local_ref(url):
                return {**content, "image_url": {**image_url, "url": to_data_url(url)}}
        elif isinstance(image_url, str):
            url = image_url.strip()
            if is_local_ref(url):
                return {**content, "image_url": {"url": to_data_url(url)}}

    return {key: prepare_content(value) for key, value in content.items()}


def is_local_ref(url: str) -> bool:
    if not url:
        return False
    lowered = url.lower()
    if lowered.startswith(("http://", "https://", "data:")):
        return False
    return lowered.startswith("file://") or url.startswith(("/", "./", "../", "~"))


def to_data_url(url: str) -> str:
    path = resolve_ref(url)
    mime_type = mimetypes.guess_type(path.name)[0]
    if not mime_type or not mime_type.startswith("image/"):
        raise ValueError(f"Image attachment must have an image MIME type: {path}")

    # Re-encoding is ~300ms for a phone screenshot and the same images are
    # re-encoded on every model call in a turn (one turn made 94), so keep the
    # finished data URLs. Keyed on identity+size+mtime: same file, same bytes.
    try:
        stat = path.stat()
        cache_key = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        cache_key = None
    if cache_key is not None:
        cached = _DATA_URL_CACHE.get(cache_key)
        if cached is not None:
            return cached

    raw = path.read_bytes()
    data_url = _encode_data_url(raw, mime_type)

    if cache_key is not None:
        # Small bound: a turn touches a handful of images, and this must never
        # grow with the number of chats that embedded images.
        if len(_DATA_URL_CACHE) >= DATA_URL_CACHE_LIMIT:
            _DATA_URL_CACHE.clear()
        _DATA_URL_CACHE[cache_key] = data_url
    return data_url


def _encode_data_url(raw: bytes, mime_type: str) -> str:
    # Every model request re-encodes every image still in history, so an
    # unshrunk photo is paid on every single call: six 1290x2796 phone
    # screenshots were 5.6 MB of base64 per request and ~17s TTFT versus
    # 2.3 MB / ~7s for the same pixels as JPEG. Shrink once here.
    shrunk = shrink_image_bytes(raw, mime_type)
    if shrunk is not None:
        payload, shrunk_mime = shrunk
        return f"data:{shrunk_mime};base64," + base64.b64encode(payload).decode("utf-8")
    return f"data:{mime_type};base64," + base64.b64encode(raw).decode("utf-8")


def shrink_image_bytes(
    data: bytes,
    mime_type: str,
    *,
    max_pixels: int | None = None,
    quality: int | None = None,
) -> tuple[bytes, str] | None:
    """Downscale/re-encode an image for model transport; None means keep as-is.

    Screenshots are the dominant case: a 1290x2796 phone PNG is ~1 MB, and base64
    inflates that by a third. Re-encoding to JPEG at a sane pixel budget cuts the
    request body by 4-10x with no loss of readable text, which is what dominates
    time-to-first-token on the gateway.

    Returns ``(bytes, mime_type)`` or ``None`` when the image is already small
    enough that re-encoding would not help (or when the format is not one PIL
    can round-trip).
    """
    limit = MAX_IMAGE_PIXELS if max_pixels is None else int(max_pixels)
    jpeg_quality = MAX_IMAGE_JPEG_QUALITY if quality is None else int(quality)
    if limit <= 0 or jpeg_quality <= 0:
        return None

    try:
        with Image.open(io.BytesIO(data)) as probe:
            pixels = probe.width * probe.height
            # Already cheap to ship and small enough to read: leave it alone so
            # icons, diagrams and tiny screenshots are not recompressed.
            if pixels <= limit and len(data) <= SHRINK_SKIP_BYTES:
                return None
        compressed = compress_image(data, max_pixels=limit, quality=jpeg_quality)
    except Exception:
        # Any decode/encode failure keeps the original bytes: a model that can
        # read the original must never be broken by an optimisation here.
        return None

    if not compressed or len(compressed) >= len(data):
        return None
    return compressed, "image/jpeg"


def resolve_ref(url: str) -> Path:
    raw_path = unquote(urlparse(url).path) if url.lower().startswith("file://") else url
    path = Path(raw_path).expanduser()
    candidates = [path]
    if raw_path.startswith("/a0/"):
        from helpers import files

        candidates.append(Path(files.fix_dev_path(raw_path)))
    elif not path.is_absolute():
        from helpers import files

        candidates.append(Path(files.get_abs_path(raw_path)))

    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.exists() and candidate.is_file():
            return candidate

    raise FileNotFoundError(f"Image attachment path does not exist: {raw_path}")


def compress_image(image_data: bytes, *, max_pixels: int = 256_000, quality: int = 50) -> bytes:
    """Compress an image by scaling it down and converting to JPEG with quality settings.
    
    Args:
        image_data: Raw image bytes
        max_pixels: Maximum number of pixels in the output image (width * height)
        quality: JPEG quality setting (1-100)
    
    Returns:
        Compressed image as bytes
    """
    # load image from bytes
    img = Image.open(io.BytesIO(image_data))

    # Phone photos store rotation in EXIF (Orientation=6 etc.); without this a
    # portrait shot is re-encoded sideways and stays sideways for the model.
    try:
        from PIL import ImageOps

        img = ImageOps.exif_transpose(img) or img
    except Exception:
        pass

    try:
        limit = int(max_pixels)
    except (TypeError, ValueError):
        limit = 256_000
    if limit <= 0:
        # A non-positive budget resized to 0x0, which PIL rejects with
        # "height and width must be > 0" instead of the default behaviour.
        limit = 256_000

    # calculate scaling factor to get to max_pixels
    current_pixels = img.width * img.height
    if current_pixels > limit:
        scale = math.sqrt(limit / current_pixels)
        new_width = max(1, int(img.width * scale))
        new_height = max(1, int(img.height * scale))
        img = img.resize((new_width, new_height), Image.Resampling.LANCZOS)

    # JPEG cannot encode alpha or 16-bit modes: "cannot write mode LA as JPEG".
    # Converting straight to RGB keeps the (usually black) RGB values under a fully
    # transparent pixel, so transparent screenshot areas turned black; composite
    # onto white instead.
    if img.mode not in ("RGB", "L"):
        if img.mode in ("RGBA", "LA", "PA") or (
            img.mode == "P" and "transparency" in img.info
        ):
            try:
                rgba = img.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                img = background
            except (ValueError, OSError):
                img = img.convert("RGB")
        else:
            img = img.convert("RGB")
    
    # save as JPEG with compression
    output = io.BytesIO()
    img.save(output, format='JPEG', quality=quality, optimize=True)
    return output.getvalue()

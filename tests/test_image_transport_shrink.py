"""Images inlined into a model request must be shrunk, not shipped at native size.

Measured on the live gateway: six 1290x2796 phone screenshots were 6.7 MB of
base64 per request and ~12.9s time-to-first-token; the same pixels as
downscaled JPEG were 1.0 MB and ~4.4s. `prepare_content` runs on every message
of every request, so a regression here taxes every call in a chat.
"""

import base64
import io
import sys
from pathlib import Path

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import images


def _phone_png(path: Path, size=(1290, 2796)) -> Path:
    # Noise-heavy, like a camera photo or a screenshot of a product listing:
    # PNG cannot compress this well, which is why the real payloads were ~1 MB.
    img = Image.effect_noise(size, 64).convert("RGB")
    img.save(path, format="PNG")
    return path


def _decoded(data_url: str) -> bytes:
    header, _, payload = data_url.partition(",")
    assert header.startswith("data:image/"), header
    return base64.b64decode(payload)


def test_native_phone_screenshot_is_shrunk_for_transport(tmp_path):
    path = _phone_png(tmp_path / "IMG_3233.png")
    original = path.stat().st_size

    data_url = images.to_data_url(str(path))

    # MIME must describe the bytes actually encoded, not the source filename:
    # re-encoded output is JPEG.
    assert data_url.startswith("data:image/jpeg;base64,")
    encoded = _decoded(data_url)
    assert len(encoded) < original / 2, (len(encoded), original)

    with Image.open(io.BytesIO(encoded)) as out:
        pixels = out.width * out.height
        assert pixels <= images.MAX_IMAGE_PIXELS
        # Still large enough to read on-screen text.
        assert out.width >= 400


def test_prepare_content_shrinks_local_image_in_history(tmp_path):
    path = _phone_png(tmp_path / "shot.png")
    content = [{"type": "image_url", "image_url": {"url": str(path)}}]

    prepared = images.prepare_content(content)

    url = prepared[0]["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    assert len(url) < path.stat().st_size


def test_small_icon_is_not_recompressed(tmp_path):
    path = tmp_path / "icon.png"
    Image.new("RGB", (48, 48), (12, 34, 56)).save(path, format="PNG")

    data_url = images.to_data_url(str(path))

    # Under the skip budget: PNG stays PNG so tiny diagrams keep their edges.
    assert data_url.startswith("data:image/png;base64,")


def test_encoding_is_memoized_per_file(tmp_path):
    path = _phone_png(tmp_path / "cached.png", size=(900, 1600))
    images._DATA_URL_CACHE.clear()

    first = images.to_data_url(str(path))
    second = images.to_data_url(str(path))

    assert first == second
    assert len(images._DATA_URL_CACHE) == 1


def test_corrupt_image_falls_back_to_original_bytes(tmp_path):
    path = tmp_path / "broken.png"
    payload = b"\x89PNG\r\n\x1a\n" + b"not-really-a-png" * 4000
    path.write_bytes(payload)

    data_url = images.to_data_url(str(path))

    assert _decoded(data_url) == payload

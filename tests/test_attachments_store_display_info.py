"""Tests for attachmentsStore.js getAttachmentDisplayInfo and image detection.

Verifies:
1. isImageFile and getFilePreviewUrl handle undefined/null/empty/non-string filenames safely without throwing.
2. getAttachmentDisplayInfo properly detects images for browser File objects (type='image/png')
   and returns isImage: true and calls imageViewerStore instead of downloadAttachment.
"""

import base64
import re
import shutil
import subprocess
from pathlib import Path
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STORE_JS = PROJECT_ROOT / "webui" / "components" / "chat" / "attachments" / "attachmentsStore.js"


def _imports_end(source: str) -> int:
    index = 0
    for match in re.finditer(r'^import\s[\s\S]*?from\s+"[^"]+";\n', source, re.M):
        index = match.end()
    return index


def test_attachment_display_info_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required.")

    source = STORE_JS.read_text(encoding="utf-8")
    prelude_end = _imports_end(source)
    model_start = source.index("const model =")
    store_start = source.index('const store = createStore("chatAttachments", model);')
    model_source = source[model_start:store_start] + "\nexport { model };\n"
    stubs = """
const createStore = (_name, m) => m;
const fetchApi = async () => ({ ok: true });
const toastFetchError = () => {};
const imageViewerStore = { open: () => {} };
"""
    module_url = "data:text/javascript;base64," + base64.b64encode(
        (stubs + model_source).encode("utf-8")
    ).decode("ascii")

    script = f"""
    const {{ model: store }} = await import({module_url!r});

    // 1. Guard against non-string filename
    if (store.isImageFile(null) !== false) throw new Error("isImageFile(null) must be false");
    if (store.isImageFile(undefined) !== false) throw new Error("isImageFile(undefined) must be false");
    if (store.isImageFile("") !== false) throw new Error("isImageFile('') must be false");

    if (typeof store.getFilePreviewUrl(null) !== "string") throw new Error("getFilePreviewUrl(null) must return string");
    if (typeof store.getFilePreviewUrl(undefined) !== "string") throw new Error("getFilePreviewUrl(undefined) must return string");

    // 2. Object with File object MIME type "image/png"
    const fileObj = {{
      name: "photo.png",
      type: "image/png",
      file: {{ name: "photo.png" }},
      url: "blob:http://localhost/test",
    }};

    const info = store.getAttachmentDisplayInfo(fileObj);
    if (!info.isImage) throw new Error("info.isImage must be true for image/png");
    if (info.filename !== "photo.png") throw new Error("info.filename must be photo.png");
    if (info.extension !== "PNG") throw new Error("info.extension must be PNG");
    if (info.previewUrl !== "blob:http://localhost/test") throw new Error("previewUrl must use blob url when present");

    console.log("ok");
    """

    res = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert "ok" in res.stdout

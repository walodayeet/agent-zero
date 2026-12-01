"""The message render cache must reuse only when every render input is equal.

These run the real `webui/js/message-render-cache.js` under node; each assertion
pins one input that has been silently missing from the signature at some point
(process-group key, tool-args preference, same-length content rewrites).
"""

import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT_ROOT / "tests" / "message_render_cache.mjs"


def test_render_cache_signature_contract():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required to exercise the render cache.")

    result = subprocess.run(
        [node, str(SCRIPT)],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "all assertions passed" in result.stdout

"""Importing the Telegram client must not drag in aiogram.

`aiogram` measured +200 MB anon RSS / 5.45 s / 817 modules on this install. A
module-level `from aiogram import Bot` charged that to any process that touched
the plugin's helpers, whether or not a bot was configured — and nothing is
configured on a stock box. The symbols are now imported inside the functions that
use them, with `from __future__ import annotations` keeping the hints as strings.
"""

from __future__ import annotations

import importlib
import pytest
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_importing_the_client_does_not_load_aiogram():
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "import importlib\n"
        "importlib.import_module('plugins._telegram_integration.helpers.telegram_client')\n"
        "print(any(k == 'aiogram' or k.startswith('aiogram.') for k in sys.modules))\n"
    ) % str(REPO)
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=180
    )
    assert out.returncode == 0, out.stderr[-800:]
    assert out.stdout.strip().endswith("False"), "importing the client pulled in aiogram"




def test_build_inline_keyboard_resolves_aiogram_lazily():
    """A real call must still work, importing aiogram only at that point.

    Skipped when aiogram is absent: this test necessarily loads the +200 MB graph
    into the *test* process, which is the cost the refactor exists to avoid. The
    subprocess test above covers the no-aiogram case without paying it.
    """
    pytest.importorskip("aiogram")
    sys.path.insert(0, str(REPO))
    module = importlib.import_module("plugins._telegram_integration.helpers.telegram_client")
    keyboard = module.build_inline_keyboard([[{"text": "Go", "url": "https://example.com"}]])
    assert keyboard is not None

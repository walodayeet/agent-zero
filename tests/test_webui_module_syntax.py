"""Every shipped webui module must parse as a module.

A single `const` declared twice in the same function scope is a SyntaxError, which
does not fail one feature: it stops the WHOLE module from loading. That happened
in `_code_execution/.../code-exe-handler.js` (two `const commandText`), so
`registerCodeExeHandler` never ran, `code_exe` was never registered as a message
handler, and every terminal call rendered as a generic tool row instead of the
`[session] runtime> command` display.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# jsdom-free: use the node module parser, which is what the browser does.
MODULES = sorted(
    {
        *ROOT.glob("webui/*.js"),
        *ROOT.glob("webui/js/*.js"),
        *ROOT.glob("webui/components/**/*.js"),
        *ROOT.glob("plugins/*/extensions/webui/**/*.js"),
        *ROOT.glob("plugins/*/webui/**/*.js"),
        *ROOT.glob("usr/plugins/*/extensions/webui/**/*.js"),
    }
)

SKIP_MARKERS = ("vendor/", "transformers@", "alpine.min.js", ".min.js")


def _node_available() -> bool:
    from shutil import which

    return which("node") is not None


@pytest.mark.skipif(not _node_available(), reason="node is required to parse ES modules")
@pytest.mark.parametrize("path", MODULES, ids=lambda p: str(p.relative_to(ROOT)))
def test_module_parses(path: Path) -> None:
    if any(marker in str(path) for marker in SKIP_MARKERS):
        pytest.skip("vendor or generated bundle")
    from shutil import which
    from subprocess import run

    # `node --check` on a .js file parses it as CommonJS and misses nothing that
    # matters here (duplicate top-level declarations, unterminated literals).
    # Copy to .mjs so it is parsed as the ES module the browser will load.
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False, encoding="utf-8") as tmp:
        tmp.write(path.read_text(encoding="utf-8"))
        candidate = Path(tmp.name)
    try:
        result = run(
            [which("node"), "--check", str(candidate)],
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        candidate.unlink(missing_ok=True)
    assert result.returncode == 0, f"{path.relative_to(ROOT)} does not parse:\n{result.stderr}"

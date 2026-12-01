"""Deterministic checks for the rules in `coding standards.md`.

Stdlib only, so it runs anywhere without installing ruff or anything else.
Every rule that *can* be mechanical is here; the rest stays prose in
`coding standards.md` for the review agent.

Usage:
    python3 scripts/check_banned_patterns.py            # whole repo
    python3 scripts/check_banned_patterns.py path/...   # specific paths

Exit codes:
    0  no findings
    1  findings (printed)

Deliberately conservative: each check reports only what it can prove from the
source text, so false positives stay near zero and the check can gate CI.
"""

from __future__ import annotations

import ast
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
    ".conda",
    "tmp",
    "usr/chats",
    "usr/uploads",
    "usr/plugins/a0_skill_eval/data",
    "usr/plugins/a0_skill_evolve/data",
}

Finding = tuple[str, int, str, str]  # path, line, rule, message


def _skip(path: Path) -> bool:
    rel = path.relative_to(ROOT).as_posix()
    for chunk in SKIP_DIRS:
        if rel == chunk or rel.startswith(chunk + "/"):
            return True
    return False


def _iter(patterns: list[str], suffixes: tuple[str, ...]) -> list[Path]:
    out: list[Path] = []
    for pattern in patterns:
        for path in ROOT.rglob(pattern):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            if _skip(path):
                continue
            out.append(path)
    return sorted(set(out))


# ---------------------------------------------------------------- rule: tests

ASSERT_SOURCE_MARKERS = (
    "read_text()",
    "read_bytes()",
    ".read()",
    "open(__file__",
    "inspect.getsource",
)


def check_source_text_assertions(paths: list[Path]) -> list[Finding]:
    """Standard 2: a test must not assert on a module's source text."""
    findings: list[Finding] = []
    for path in paths:
        if not (path.name.startswith("test_") or path.name.endswith("_test.py")):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assert):
                continue
            segment = ast.get_source_segment(_read(path), node) or ""
            for marker in ASSERT_SOURCE_MARKERS:
                if marker in segment:
                    findings.append(
                        (
                            str(path.relative_to(ROOT)),
                            node.lineno,
                            "source-text-assertion",
                            f"assert reads source text ({marker}); assert on the returned value instead",
                        )
                    )
                    break
    return findings


_read_cache: dict[Path, str] = {}


def _read(path: Path) -> str:
    if path not in _read_cache:
        try:
            _read_cache[path] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            _read_cache[path] = ""
    return _read_cache[path]


# ------------------------------------------------------------ rule: boundaries

FORBIDDEN_IMPORT_ROOTS = {
    "helpers": ("plugins", "extensions"),
    "tools": ("plugins", "extensions"),
}

CONTEXT_IMPORT_RE = re.compile(r"^\s*from\s+helpers\.context\s+import", re.MULTILINE)


def check_import_boundaries(paths: list[Path]) -> list[Finding]:
    """Standard 7/8/9: no upward imports, no helpers.context for AgentContext."""
    findings: list[Finding] = []
    for path in paths:
        rel = path.relative_to(ROOT)
        top = rel.parts[0] if rel.parts else ""
        bad = FORBIDDEN_IMPORT_ROOTS.get(top)
        for line_no, line in enumerate(_read(path).splitlines(), start=1):
            if bad:
                for target in bad:
                    if re.match(rf"^\s*(from|import)\s+{target}\b", line):
                        findings.append(
                            (
                                str(rel),
                                line_no,
                                "import-boundary",
                                f"{top}/ must not import {target}/",
                            )
                        )
            if CONTEXT_IMPORT_RE.match(line):
                findings.append(
                    (
                        str(rel),
                        line_no,
                        "agentcontext-import",
                        "import AgentContext from `agent`, not `helpers.context`",
                    )
                )
    return findings


# ------------------------------------------------------- rule: error handling

SILENT_EXCEPT_RE = re.compile(r"except[^:]*:\s*(?:#.*)?\n\s*pass\b")


def check_silent_except(paths: list[Path]) -> list[Finding]:
    """Standard 10: `except: pass` needs a comment naming what is swallowed."""
    findings: list[Finding] = []
    for path in paths:
        text = _read(path)
        if not text:
            continue
        for match in SILENT_EXCEPT_RE.finditer(text):
            snippet = match.group(0)
            if "#" in snippet.split("pass")[0]:
                continue
            line_no = text.count("\n", 0, match.start()) + 1
            findings.append(
                (
                    str(path.relative_to(ROOT)),
                    line_no,
                    "silent-except",
                    "`except: pass` without a comment naming what is swallowed",
                )
            )
    return findings


# ---------------------------------------------------------- rule: markdown tone

EMPHASIS_RE = re.compile(r"\b(?:IMPORTANT|CRITICAL|NEVER|ALWAYS|MUST)[!]{1,}|important!|never!", re.IGNORECASE)


def check_emphasis(paths: list[Path]) -> list[Finding]:
    """Standard 12: no shouted emphasis in prompts or skill markdown."""
    findings: list[Finding] = []
    for path in paths:
        text = _read(path)
        for line_no, line in enumerate(text.splitlines(), start=1):
            if EMPHASIS_RE.search(line):
                findings.append(
                    (
                        str(path.relative_to(ROOT)),
                        line_no,
                        "shouted-emphasis",
                        "emphasis markers worsen model results; state it plainly",
                    )
                )
    return findings


# ------------------------------------------------------------------ rule: size

MAX_SKILL_BYTES = 24_000
MAX_AGENTS_BYTES = 24_000


def check_file_sizes(paths: list[Path]) -> list[Finding]:
    """Skills and AGENTS.md past a size where most of the text is unread."""
    findings: list[Finding] = []
    for path in paths:
        if path.name not in {"SKILL.md", "AGENTS.md"}:
            continue
        size = path.stat().st_size
        limit = MAX_SKILL_BYTES if path.name == "SKILL.md" else MAX_AGENTS_BYTES
        if size > limit:
            findings.append(
                (
                    str(path.relative_to(ROOT)),
                    1,
                    "oversized-instructions",
                    f"{size} bytes > {limit}; prune content the model already knows",
                )
            )
    return findings


def main(argv: list[str]) -> int:
    patterns = argv or ["**/*.py", "**/*.md"]
    py = _iter([p for p in patterns if p.endswith(".py")] or ["**/*.py"], (".py",))
    md = _iter([p for p in patterns if p.endswith(".md")] or ["**/*.md"], (".md",))
    if argv:
        py = [p for p in py if any(str(p).endswith(a) or a in str(p) for a in argv)]
        md = [p for p in md if any(str(p).endswith(a) or a in str(p) for a in argv)]

    findings: list[Finding] = []
    findings += check_source_text_assertions(py)
    findings += check_import_boundaries(py)
    findings += check_silent_except(py)
    findings += check_emphasis(md)
    findings += check_file_sizes(md)

    if not findings:
        print(f"check_banned_patterns: clean ({len(py)} py, {len(md)} md)")
        return 0

    for path, line, rule, message in sorted(findings):
        print(f"{path}:{line}: [{rule}] {message}")
    print(f"\n{len(findings)} finding(s)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

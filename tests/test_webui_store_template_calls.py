"""Every `$store.<name>.<method>()` used by a template must exist on that store.

`chats-list.html` is the fallback list view (used when no list-view plugin is
registered). A method renamed or removed in `chats-store.js` therefore blanks the
sidebar silently: Alpine throws `x is not a function` inside the effect and the
list never renders. This pins the template→store surface.
"""

import re
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

STORES = {
    "chats": PROJECT_ROOT / "webui" / "components" / "sidebar" / "chats" / "chats-store.js",
    "projectScope": PROJECT_ROOT / "usr/plugins/a0_nested_projects/webui/projects-scope-store.js",
}

# Only direct method calls: `$store.chats.toggleChildren(...)`. Property reads are
# ambiguous (they can address store *data*, e.g. `$store.chats.selectedContext.id`).
CALL_RE = re.compile(r"\$store\.([A-Za-z_$][\w$]*)\.([A-Za-z_$][\w$]*)\(")


def _defined_members(source: str) -> set[str]:
    members = set(re.findall(r"\n\s{2}(?:async\s+)?(?:get\s+)?([A-Za-z_$][\w$]*)\s*\(", source))
    members.update(re.findall(r"\n\s{2}([A-Za-z_$][\w$]*)\s*:", source))
    return members


def _templates() -> list[Path]:
    paths = list((PROJECT_ROOT / "webui").rglob("*.html"))
    paths.extend((PROJECT_ROOT / "usr" / "plugins").rglob("*.html"))
    return paths


def test_template_store_calls_resolve_to_real_members():
    members = {
        name: _defined_members(path.read_text(encoding="utf-8"))
        for name, path in STORES.items()
        if path.exists()
    }

    missing: list[str] = []
    for template in _templates():
        text = template.read_text(encoding="utf-8")
        for store_name, member in CALL_RE.findall(text):
            if store_name not in members:
                continue
            if member not in members[store_name]:
                missing.append(
                    f"{template.relative_to(PROJECT_ROOT)}: $store.{store_name}.{member}()"
                )

    assert not missing, "template calls reference undefined store members:\n" + "\n".join(
        sorted(set(missing))
    )

"""Sidebar row actions must not sit inside the row's own click target.

`chat_row_rendered` seam buttons are appended to the row container. Putting one
inside `.chat-list-button` (the element that carries the row's select handler)
made the button cover the label: a press that started on it produced no `click`
once the row re-rendered, so clicking a chat silently did nothing and the user
had to reload to switch. Verified live: 3/3 switches failed with the button in
the label and 3/3 succeeded once it moved to the row.
"""

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SEAM = REPO / "usr/plugins/a0_ui_seams/extensions/webui/chat_row_rendered/seam_chat_row.js"


def test_row_seam_button_is_appended_to_the_row_not_the_label() -> None:
    source = SEAM.read_text(encoding="utf-8")
    assert 'element.querySelector(".chat-container") || element' in source
    assert "row.appendChild(button)" in source
    assert "element.appendChild(button)" not in source
    assert '.querySelector(".chat-list-button")' not in source
    assert "(anchor || element).appendChild(button)" not in source


def test_row_seam_button_never_propagates_its_click_to_selection() -> None:
    source = SEAM.read_text(encoding="utf-8")
    assert "event.stopPropagation()" in source


def test_process_group_seam_icon_is_an_element_not_literal_text() -> None:
    """A bare `textContent = "content_copy"` renders the ligature name as text.

    Material Symbols resolve ligature names only through the icon font; assigning
    the name as plain text means a missing/unresolved font shows the string
    "content_copy" in the header. webui/js/AGENTS.md requires an x-icon element
    for dynamically created Material Symbols.
    """
    source = (
        REPO
        / "usr/plugins/a0_ui_seams/extensions/webui/process_group_actions/seam_group_actions.js"
    ).read_text(encoding="utf-8")

    assert 'button.textContent = "content_copy"' not in source
    assert 'document.createElement("x-icon")' in source
    assert 'icon.name = "content_copy"' in source
    assert "button.appendChild(icon)" in source

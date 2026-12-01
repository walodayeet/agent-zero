"""Static guards for the WebUI plugin seams.

These are cheap source assertions: the runtime behaviour is covered by the
browser smoke checks, but the seams must not disappear silently in a merge.
"""

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def read(*parts: str) -> str:
    return PROJECT_ROOT.joinpath(*parts).read_text(encoding="utf-8")


def test_message_pipeline_exposes_plugin_seams():
    source = read("webui", "js", "messages.js")
    for point in (
        '"message_before_render"',
        '"message_rendered"',
        '"get_message_actions"',
        '"process_step_rendered"',
        '"process_group_rendered"',
        '"process_group_actions"',
    ):
        assert point in source, point


def test_chat_rows_expose_a_render_seam():
    source = read("webui", "components", "sidebar", "chats", "chat-tree.html")
    assert "chat_row_rendered" in source
    assert "window.a0ChatRowRendered" in source


def test_group_actions_slot_has_styling():
    css = read("webui", "components", "messages", "process-group", "process-group.css")
    assert ".process-group-actions" in css


def test_reference_plugin_ships_one_extension_per_seam():
    root = PROJECT_ROOT / "usr" / "plugins" / "a0_ui_seams" / "extensions" / "webui"
    expected = {
        "chat_row_rendered": ".js",
        "process_group_actions": ".js",
        "get_message_actions": ".js",
        "message_before_render": ".js",
        "chat-input-bottom-actions-end": ".html",
    }
    for point, suffix in expected.items():
        files = list((root / point).glob(f"*{suffix}"))
        assert files, f"missing extension for {point}"

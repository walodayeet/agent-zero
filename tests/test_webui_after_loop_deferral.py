"""`set_messages_after_loop` must not put plugin decoration on the render path.

The message renderer awaits that hook per batch, so a plugin that sweeps the
whole chat history inline stalls the next render. While it stalled, further
state pushes were consumed (the sequencer keeps one waiting batch) and a row's
last content change could be lost — measured 1–7.5 s per batch and a truncated
answer that only a reload fixed.
"""

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
A2UI_HOOK = REPO / "usr/plugins/a2ui_zero/extensions/webui/set_messages_after_loop/render.js"


def test_a2ui_after_loop_hook_defers_its_sweep() -> None:
    source = A2UI_HOOK.read_text(encoding="utf-8")
    assert "requestIdleCallback" in source
    # The hook must return before touching the DOM/plugin store.
    hook = source[source.index("export default function afterMessages"):]
    assert "store.afterMessages(batch)" not in hook.split("function schedule")[0]
    assert "Promise.resolve()" in source

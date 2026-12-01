"""`code_execution_remote` must answer wait/background instead of blocking silently.

The connector returns output in-request (op_id + future); it has no task id to
poll, so a background request cannot be honoured. Before this guard the flags were
ignored and the call blocked for the full exec timeout.
"""

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SOURCE = REPO / "plugins/_a0_connector/tools/code_execution_remote.py"


def test_background_flags_are_handled_explicitly() -> None:
    source = SOURCE.read_text(encoding="utf-8")

    assert "wants_background" in source
    assert "cannot run in the background" in source
    # Must use the module's real helper; `_coerce_flag` lives in _code_execution.
    assert "coerce_bool(background, False)" in source
    assert "not coerce_bool(self.args.get(\"wait\"), True)" in source
    assert "_coerce_flag(" not in source


def test_guard_only_rejects_executing_runtimes() -> None:
    source = SOURCE.read_text(encoding="utf-8")
    # `output`/`reset` are polling/cleanup calls: never background-blocked.
    assert 'wants_background and runtime in {"terminal", "python", "nodejs"}' in source

"""Context-less agents must not write synthetic turns into the live metrics file."""

from helpers.turn_metrics import TurnMetrics


def test_contextless_turn_metrics_are_not_persisted(tmp_path, monkeypatch):
    target = tmp_path / "turns.jsonl"
    monkeypatch.setenv("A0_TURN_METRICS_FILE", str(target))

    TurnMetrics("", model="").end("ok")
    assert not target.exists() or target.read_text() == ""

    TurnMetrics("real-context", model="m").end("ok")
    lines = target.read_text().splitlines()
    assert len(lines) == 1 and '"context":"real-context"' in lines[0]

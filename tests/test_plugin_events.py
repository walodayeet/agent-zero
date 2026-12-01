"""Plugin event bus: ordering, isolation, re-entrancy, capability gate."""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from helpers import files, plugin_capabilities as caps, plugin_events as events


@pytest.fixture()
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_base_dir", str(tmp_path))
    monkeypatch.setenv("A0_PLUGIN_GATE", "shadow")
    caps._MANIFEST_CACHE.clear()
    caps._SEEN.clear()
    plugin_dir = tmp_path / "usr" / "plugins" / "event_plugin"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text(
        "name: event_plugin\ncapabilities:\n  - fs.write.any\n",
        encoding="utf-8",
    )
    yield tmp_path
    for event, subs in events.list_subscribers().items():
        for sub in subs:
            events.unsubscribe(sub["plugin"], event)


def _audit_lines(base: Path) -> list[dict]:
    import json

    path = base / "usr" / "state" / "plugin_audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _exec_in_plugin(body: str, plugin: str = "event_plugin"):
    path = f"/tmp/state/usr/plugins/{plugin}/probe.py"
    namespace = {}
    exec(compile(body, path, "exec"), namespace)
    return namespace


def test_priority_order_and_registration_stability(state):
    calls: list[str] = []
    events.subscribe("order", lambda payload: calls.append("low"), plugin="pa", priority=-1)
    events.subscribe("order", lambda payload: calls.append("high_a"), plugin="pb", priority=10)
    events.subscribe("order", lambda payload: calls.append("mid_a"), plugin="pc", priority=0)
    events.subscribe("order", lambda payload: calls.append("high_b"), plugin="pd", priority=10)
    events.subscribe("order", lambda payload: calls.append("mid_b"), plugin="pe", priority=0)

    results = events.publish("order", {"x": 1})

    assert calls == ["high_a", "high_b", "mid_a", "mid_b", "low"]
    assert [item["plugin"] for item in results] == ["pb", "pd", "pc", "pe", "pa"]
    assert all(item["ok"] for item in results)


def test_payload_and_value_passed_through(state):
    seen = {}

    def handler(payload):
        seen.update(payload)
        return "ok"

    events.subscribe("payload", handler, plugin="pa")
    results = events.publish("payload", {"n": 2})

    assert seen == {"n": 2}
    assert results == [{"plugin": "pa", "ok": True, "value": "ok"}]


def test_exceptions_are_captured_not_raised(state):
    calls: list[str] = []

    def boom(payload):
        calls.append("boom")
        raise ValueError("kaboom")

    events.subscribe("boom_event", boom, plugin="bad", priority=5)
    events.subscribe("boom_event", lambda payload: calls.append("after"), plugin="good")

    results = events.publish("boom_event")

    assert calls == ["boom", "after"]
    assert results[0]["ok"] is False
    assert "ValueError: kaboom" in results[0]["error"]
    assert results[0]["plugin"] == "bad"
    assert results[1] == {"plugin": "good", "ok": True, "value": None}


def test_nested_publish_is_queued_after_current_event(state):
    order: list[str] = []

    def outer(payload):
        order.append("outer")
        events.publish("inner", {"from": "outer"})

    events.subscribe("inner", lambda payload: order.append(f"inner:{payload['from']}"), plugin="pi")
    events.subscribe("outer", outer, plugin="po")

    results = events.publish("outer")

    assert order == ["outer", "inner:outer"]
    assert [item["plugin"] for item in results] == ["po", "pi"]


def test_reentrancy_depth_cap_drops_with_error(state):
    def loop(payload):
        events.publish("deep")

    events.subscribe("deep", loop, plugin="looper")
    results = events.publish("deep")

    assert len(results) == events.MAX_DEPTH + 1
    assert all(item["ok"] for item in results[: events.MAX_DEPTH])
    tail = results[-1]
    assert tail["ok"] is False
    assert "depth limit" in tail["error"]


def test_unsubscribe_scoped_to_plugin_and_event(state):
    events.subscribe("a", lambda payload: "a1", plugin="pa")
    events.subscribe("b", lambda payload: "b1", plugin="pa")
    events.subscribe("a", lambda payload: "a2", plugin="pb")

    assert events.unsubscribe("pa", "a") == 1
    assert [item["plugin"] for item in events.publish("a")] == ["pb"]
    assert [item["plugin"] for item in events.publish("b")] == ["pa"]

    assert events.unsubscribe("pa") == 1
    assert events.publish("b") == []
    assert events.list_subscribers() == {"a": [{"plugin": "pb", "priority": 0}]}


def test_list_subscribers_reports_priority_order(state):
    events.subscribe("ls", lambda payload: None, plugin="low")
    events.subscribe("ls", lambda payload: None, plugin="high", priority=5)

    assert events.list_subscribers()["ls"] == [
        {"plugin": "high", "priority": 5},
        {"plugin": "low", "priority": 0},
    ]


def test_invalid_subscribe_arguments(state):
    with pytest.raises(ValueError):
        events.subscribe("", lambda payload: None, plugin="p")
    with pytest.raises(ValueError):
        events.subscribe("x", lambda payload: None, plugin="")
    with pytest.raises(TypeError):
        events.subscribe("x", "not-callable", plugin="p")  # type: ignore[arg-type]


def test_core_publisher_allowed_in_enforce_mode(state, monkeypatch):
    monkeypatch.setenv("A0_PLUGIN_GATE", "enforce")
    events.subscribe("core", lambda payload: "fine", plugin="core_listener")

    assert events.publish("core") == [{"plugin": "core_listener", "ok": True, "value": "fine"}]


def test_plugin_publisher_is_allowed_in_shadow_mode_but_audited(state):
    namespace = _exec_in_plugin(
        "from helpers import plugin_events as e\n"
        "results = e.publish('shadowed', {'k': 1})\n"
    )
    assert namespace["results"] == []
    lines = _audit_lines(state)
    assert any(
        item["plugin"] == "event_plugin" and item["capability"] == "events.publish"
        for item in lines
    ), lines


def test_plugin_publisher_denied_in_enforce_mode(state, monkeypatch):
    monkeypatch.setenv("A0_PLUGIN_GATE", "enforce")
    with pytest.raises(caps.PluginCapabilityDenied):
        _exec_in_plugin("from helpers import plugin_events as e\ne.publish('denied')\n")

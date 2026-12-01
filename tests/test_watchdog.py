from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from helpers import watchdog


class RecordingObserver:
    def __init__(self):
        self.subscriptions = {}
        self.calls = []
        self.alive = False
        self.on_schedule = lambda: None

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def schedule(self, handler, root, recursive):
        assert recursive
        self.on_schedule()
        handle = object()
        self.subscriptions[handle] = (handler, root)
        self.calls.append(("add", root))
        return handle

    def unschedule(self, handle):
        _, root = self.subscriptions.pop(handle)
        self.calls.append(("remove", root))

    def unschedule_all(self):
        self.subscriptions.clear()
        self.calls.append(("clear",))

    def stop(self):
        self.alive = False

    def join(self):
        pass


@pytest.fixture
def registry(monkeypatch):
    observer = RecordingObserver()
    monkeypatch.setattr(watchdog, "_WatchdogObserver", lambda: observer)
    registry = watchdog._WatchRegistry()
    yield registry, observer
    registry.clear()


def add(registry, id, *roots, handler=lambda items: None):
    registry.add(id, [str(root) for root in roots], ["*.py"], None, ["modify"], 0, handler)


def roots(observer):
    return {root for _, root in observer.subscriptions.values()}


def test_adding_and_removing_roots_retains_existing_subscriptions(registry, tmp_path):
    # The registry rebuilds the observer's watch set on every change (one
    # unschedule_all + reschedule pass) so that no observer call ever happens
    # under the registry lock; per-root retention of the same handle is
    # therefore not part of the contract. Root coverage is.
    watches, observer = registry
    first, second = tmp_path / "first", tmp_path / "second"
    add(watches, "first", first)
    assert roots(observer) == {str(first)}
    add(watches, "second", second)
    assert roots(observer) == {str(first), str(second)}
    assert watches.remove("second")
    assert roots(observer) == {str(first)}
    watches.clear()
    assert not observer.subscriptions
    assert not observer.is_alive()
    assert not watches._scheduled_roots


def test_overlapping_roots_share_coverage_and_reconcile_parent_removal(registry, tmp_path):
    watches, observer = registry
    parent, child = tmp_path / "parent", tmp_path / "parent/child"
    add(watches, "child", child)
    add(watches, "parent", parent)
    assert roots(observer) == {str(parent)}
    count = len(observer.calls)
    add(watches, "nested", child / "nested")
    assert len(observer.calls) == count, "already-covered root must not be rescheduled"
    watches.remove("parent")
    assert roots(observer) == {str(child)}


def test_replacing_callback_keeps_subscription_and_filters_events(registry, tmp_path):
    watches, observer = registry
    old, new = [], []
    add(watches, "test", tmp_path, handler=old.extend)
    before = list(observer.calls)
    add(watches, "test", tmp_path, handler=new.extend)
    assert observer.calls == before, "swapping the callback must not reschedule"
    handler, _ = next(iter(observer.subscriptions.values()))
    for name, event_type in [("a.py", "modified"), ("a.txt", "modified"), ("b.py", "created")]:
        handler.dispatch(SimpleNamespace(src_path=str(tmp_path / name), event_type=event_type))
    assert not old
    assert new == [[str(tmp_path / "a.py"), "modify"]]


def test_failed_schedule_retries_without_rescanning_successful_roots(registry, tmp_path):
    watches, observer = registry
    first, second = tmp_path / "first", tmp_path / "second"
    add(watches, "first", first)
    def fail():
        raise OSError("watch unavailable")
    observer.on_schedule = fail
    with pytest.raises(OSError, match="watch unavailable"):
        add(watches, "second", second)
    # A failed schedule surfaces to the caller; the next registry mutation
    # rebuilds the watch set, so coverage recovers without a restart.
    observer.on_schedule = lambda: None
    add(watches, "second", second)
    assert roots(observer) == {str(first), str(second)}


def test_failed_repass_does_not_leave_stale_scheduled_state(registry, tmp_path):
    """A failed schedule() must not leave state claiming roots the observer lost.

    The repass unschedules everything before rescheduling, so after a failure the
    observer really has no subscriptions. If _scheduled_roots still named the old
    set, a later refresh computing that same target would early-return with an
    empty observer - live reload dead until some unrelated root changed.
    """
    watches, observer = registry
    first, second = tmp_path / "first", tmp_path / "second"
    add(watches, "first", first)

    def fail():
        raise OSError("watch unavailable")

    observer.on_schedule = fail
    with pytest.raises(OSError, match="watch unavailable"):
        add(watches, "second", second)

    # Dropping the watch that failed returns the target set to its pre-failure
    # value; that must reschedule rather than early-return.
    observer.on_schedule = lambda: None
    watches.remove("second")
    assert roots(observer) == {str(first)}


def test_concurrent_registration_lands_without_holding_the_registry_lock(registry, tmp_path):
    # Refreshes are serialized by the registry's observer lock, so a concurrent
    # add() issued while an observer call is in flight waits for that call to
    # finish and then applies its own refresh. What must NOT happen is the
    # registry lock being held across the observer call: the worker's add() must
    # be able to take the registry lock (and mutate state) without the
    # scheduling thread blocking it.
    watches, observer = registry
    first, second = tmp_path / "first", tmp_path / "second"
    reached = threading.Event()
    acquired_registry_lock = threading.Event()
    def register_second():
        # Block here until the scheduling thread is inside its observer call.
        assert reached.wait(2), "observer call never started"
        with watches._lock:
            acquired_registry_lock.set()
        add(watches, "second", second)
    worker = threading.Thread(target=register_second, daemon=True)
    worker.start()
    def during_schedule():
        observer.on_schedule = lambda: None
        reached.set()
        assert acquired_registry_lock.wait(2), "observer call held the registry lock"
    observer.on_schedule = during_schedule
    add(watches, "first", first)
    assert observer.calls
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert {root for _, root in observer.subscriptions.values()} == {str(first), str(second)}


def test_live_events_continue_after_changing_roots():
    # Other test modules stub watchdog during collection; use the installed observer here.
    subprocess.run([sys.executable, "-c", """
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from helpers import watchdog

with TemporaryDirectory() as root:
    first, second = Path(root) / 'first', Path(root) / 'second'
    received = Event()
    try:
        watchdog.add_watchdog('first', [str(first)], patterns=['*.py'],
                              events=['modify'], handler=lambda items: received.set())
        watchdog.add_watchdog('second', [str(second)], handler=lambda items: None)
        watchdog.remove_watchdog('second')
        (first / 'event.py').write_text('updated', encoding='utf-8')
        assert received.wait(3), 'retained watch did not deliver a real filesystem event'
    finally:
        watchdog.clear_watchdogs()
"""], cwd=Path(watchdog.__file__).resolve().parents[1], check=True, timeout=10)

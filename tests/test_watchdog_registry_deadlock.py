"""Regression: watch registration must not block on the emitter thread.

The registry used to call ``observer.unschedule_all()`` while holding its own
lock. The observer's emitter thread calls back into ``registry.dispatch()``,
which needs that same lock, so an ordinary filesystem event arriving while a
plugin registered a watchdog deadlocked startup forever.
"""

import os
import threading
import time
from types import SimpleNamespace

from helpers import watchdog as watchdog_module


def _wait_until(predicate, timeout=2.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class _BlockingObserver:
    """Observer whose unschedule_all waits for a concurrent dispatch to finish."""

    def __init__(self):
        self.entered = threading.Event()
        self.dispatched = threading.Event()
        self.timed_out = False
        self.scheduled = []

    def is_alive(self):
        return True

    def start(self):
        pass

    def unschedule_all(self):
        self.entered.set()
        # Mimics BaseObserver.unschedule_all waiting on the emitter thread,
        # which is inside the registry's dispatch callback right now.
        if not self.dispatched.wait(0.5):
            self.timed_out = True

    def schedule(self, handler, root, recursive=True):
        self.scheduled.append(root)

    def stop(self):
        pass

    def join(self, timeout=None):
        pass


def test_add_does_not_deadlock_against_a_dispatch_in_flight(monkeypatch):
    observer = _BlockingObserver()
    registry = watchdog_module._WatchRegistry()
    monkeypatch.setattr(registry, "_create_observer", lambda: observer)
    registry._observer = observer

    delivered = []
    event = SimpleNamespace(
        event_type="created",
        is_synthetic=False,
        src_path="/tmp/a0-watchdog-probe/file.txt",
        dest_path="",
    )

    def emitter_thread():
        # The real emitter is already inside a dispatch when the refresh runs.
        observer.entered.wait(3.0)
        registry.dispatch("/tmp/a0-watchdog-probe", event)
        observer.dispatched.set()

    thread = threading.Thread(target=emitter_thread, name="fake-emitter", daemon=True)
    thread.start()

    started = time.monotonic()
    registry.add(
        id="probe",
        roots=["/tmp/a0-watchdog-probe"],
        patterns=None,
        ignore_patterns=None,
        events="all",
        debounce=0.0,
        handler=delivered.append,
    )
    thread.join(1.0)

    assert not observer.timed_out, "add() held the registry lock across unschedule_all()"
    assert time.monotonic() - started < 1.0
    # Zero-debounce delivery is asynchronous: the handler runs off the emitter
    # thread, so dispatch() returning is not proof it already ran.
    assert _wait_until(lambda: delivered), "zero-debounce handler never delivered"
    assert delivered == [[["/tmp/a0-watchdog-probe/file.txt", "create"]]]


class _LongWaitObserver(_BlockingObserver):
    """Same contract as _BlockingObserver with room for a slow machine."""

    def unschedule_all(self):
        self.entered.set()
        if not self.dispatched.wait(3.0):
            self.timed_out = True


def test_observer_lock_is_reentrant():
    registry = watchdog_module._WatchRegistry()
    lock = registry._observer_lock
    assert lock.acquire(timeout=0.1)
    try:
        assert lock.acquire(timeout=0.1), "_observer_lock must be an RLock"
        lock.release()
    finally:
        lock.release()


def test_zero_debounce_handler_runs_off_the_emitter_thread(monkeypatch, tmp_path):
    """A debounce=0 handler must not run on the observer's dispatch thread.

    Handlers routinely mutate the registry (plugin and extension reloads call
    add/remove/clear). Running one inline on the emitter thread blocks it on
    _observer_lock while another thread holds that lock across unschedule_all(),
    which itself waits for the dispatch to return: the same deadlock as before,
    only reached through the handler.
    """
    root = str(tmp_path / "watched")
    observer = _LongWaitObserver()
    registry = watchdog_module._WatchRegistry()
    monkeypatch.setattr(registry, "_create_observer", lambda: observer)
    registry._observer = observer

    handled = threading.Event()
    handler_calls: list[tuple[str, list]] = []
    emitter: dict[str, str] = {}

    def handler(items):
        handler_calls.append((threading.current_thread().name, items))
        registry.add(
            id="probe-inner",
            roots=[root],
            patterns=None,
            ignore_patterns=None,
            events="all",
            debounce=0.0,
            handler=lambda inner: None,
        )
        registry.remove("probe-inner")
        handled.set()

    path = os.path.join(root, "file.txt")
    event = SimpleNamespace(
        event_type="created",
        is_synthetic=False,
        src_path=path,
        dest_path="",
    )

    def emitter_thread():
        observer.entered.wait(3.0)
        emitter["name"] = threading.current_thread().name
        registry.dispatch(root, event)
        observer.dispatched.set()

    thread = threading.Thread(target=emitter_thread, name="fake-emitter", daemon=True)
    thread.start()

    started = time.monotonic()
    registry.add(
        id="probe",
        roots=[root],
        patterns=None,
        ignore_patterns=None,
        events="all",
        debounce=0.0,
        handler=handler,
    )
    thread.join(1.0)
    assert handled.wait(2.0), "zero-debounce handler never ran"
    elapsed = time.monotonic() - started

    assert not observer.timed_out, "observer mutation blocked on an in-flight dispatch"
    assert elapsed < 1.0, f"dispatch+handler took {elapsed:.2f}s"
    assert len(handler_calls) == 1
    handler_thread, items = handler_calls[0]
    assert handler_thread != emitter["name"], "handler ran on the emitter thread"
    assert handler_thread != threading.main_thread().name
    assert items == [[path, "create"]]


# --- zero-debounce deliveries must be cancellable -------------------------
#
# A debounce=0 delivery used to be an untracked threading.Timer, so remove(),
# clear() and stop() could not cancel it and it delivered against state that
# had already been torn down. Deliveries are now tracked by the registry and
# re-check their watch registration at fire time.

def _make_registry(monkeypatch):
    registry = watchdog_module._WatchRegistry()
    # add()/remove()/clear() would otherwise mutate a real observer; these tests
    # drive dispatch() by hand and only care about delivery bookkeeping.
    monkeypatch.setattr(registry, "_refresh_observer", lambda: None)
    return registry


def _add_probe(registry, root, handler, debounce=0.0):
    registry.add(
        id="probe",
        roots=[root],
        patterns=None,
        ignore_patterns=None,
        events="all",
        debounce=debounce,
        handler=handler,
    )


def _event(path, event_type="created"):
    return SimpleNamespace(
        event_type=event_type,
        is_synthetic=False,
        src_path=path,
        dest_path="",
    )


def _probe_paths(tmp_path):
    root = str(tmp_path / "watched")
    os.makedirs(root, exist_ok=True)
    return root, os.path.join(root, "file.txt")


def test_zero_debounce_delivery_is_cancelled_by_remove(monkeypatch, tmp_path):
    root, path = _probe_paths(tmp_path)
    registry = _make_registry(monkeypatch)
    delivered = []
    _add_probe(registry, root, delivered.append)

    # Holding _lock makes the race deterministic: the zero-delay timer cannot
    # deliver before the cancellation lands, because its callback needs _lock.
    with registry._lock:
        registry.dispatch(root, _event(path))
        assert registry._delivery_timers, "zero-debounce delivery was not tracked"
        assert registry.remove("probe") is True
        assert registry._delivery_timers == {}, "remove() left a delivery timer behind"
    time.sleep(0.25)
    assert delivered == [], "a removed watch still delivered its queued event"

    # Positive control: the same wiring fires exactly once when not removed.
    _add_probe(registry, root, delivered.append)
    registry.dispatch(root, _event(path))
    assert _wait_until(lambda: delivered, timeout=2.0), "zero-debounce handler never delivered"
    assert delivered == [[[path, "create"]]]
    assert _wait_until(lambda: not registry._delivery_timers, timeout=2.0)
    assert registry._delivery_timers == {}, "delivered timer leaked in the registry"


def test_zero_debounce_delivery_is_cancelled_by_clear(monkeypatch, tmp_path):
    root, path = _probe_paths(tmp_path)
    registry = _make_registry(monkeypatch)
    delivered = []
    _add_probe(registry, root, delivered.append)

    with registry._lock:
        registry.dispatch(root, _event(path))
        assert registry._delivery_timers, "zero-debounce delivery was not tracked"
        registry.clear()
        assert registry._delivery_timers == {}, "clear() left a delivery timer behind"
    time.sleep(0.25)
    assert delivered == [], "a cleared watch still delivered its queued event"

    _add_probe(registry, root, delivered.append)
    registry.dispatch(root, _event(path))
    assert _wait_until(lambda: delivered, timeout=2.0), "zero-debounce handler never delivered"
    assert delivered == [[[path, "create"]]]
    assert _wait_until(lambda: not registry._delivery_timers, timeout=2.0)
    assert registry._delivery_timers == {}, "delivered timer leaked in the registry"


def test_zero_debounce_delivery_skips_a_replaced_watch(monkeypatch, tmp_path):
    root, path = _probe_paths(tmp_path)
    registry = _make_registry(monkeypatch)
    stale, fresh = [], []
    _add_probe(registry, root, stale.append)

    with registry._lock:
        registry.dispatch(root, _event(path))
        assert registry._delivery_timers, "zero-debounce delivery was not tracked"
        assert registry.remove("probe") is True
        # Same id, same root, new _Watch object: the pending delivery belongs to
        # the old registration and must not reach the new handler.
        _add_probe(registry, root, fresh.append)
    time.sleep(0.25)
    assert stale == [], "stale delivery reached the handler of a removed watch"
    assert fresh == [], "a delivery queued for the old watch reached the re-added one"
    assert registry._delivery_timers == {}, "stale delivery timer leaked"

    # Positive control: the re-added watch still receives new events.
    registry.dispatch(root, _event(path, "modified"))
    assert _wait_until(lambda: fresh, timeout=2.0), "re-added watch never delivered"
    assert fresh == [[[path, "modify"]]]
    assert _wait_until(lambda: not registry._delivery_timers, timeout=2.0)
    assert registry._delivery_timers == {}, "delivered timer leaked in the registry"


# --- globstar pattern matching -------------------------------------------
#
# Patterns used to be matched with PurePosixPath.match(), where "**" is a
# single path segment: "**/*.py" never matched a file directly under the
# watched root, "*" never spanned directories, and the default ignore patterns
# never filtered root-level bytecode.

_GLOBSTAR_ROOT = "/tmp/a0-globstar-root"


def _globstar_matcher(patterns):
    return watchdog_module._compile_single_matcher(_GLOBSTAR_ROOT, patterns)


def _assert_matches(matcher, *relatives):
    for relative in relatives:
        path = os.path.join(_GLOBSTAR_ROOT, *relative.split("/"))
        assert matcher(path), f"{relative!r} should match"


def _assert_does_not_match(matcher, *relatives):
    for relative in relatives:
        path = os.path.join(_GLOBSTAR_ROOT, *relative.split("/"))
        assert not matcher(path), f"{relative!r} should not match"


def test_double_star_matches_files_directly_under_the_root_and_nested():
    matcher = _globstar_matcher(["**/*.py"])
    _assert_matches(matcher, "hooks.py", "pkg/lib.py", "a/b/c/d.py")
    _assert_does_not_match(matcher, "pkg/lib.txt")


def test_default_ignore_patterns_match_bytecode_at_any_depth():
    matcher = _globstar_matcher(watchdog_module._DEFAULT_IGNORE_PATTERNS)
    _assert_matches(
        matcher,
        "__pycache__/x.pyc",
        "pkg/__pycache__/x.pyc",
        "a/b/__pycache__/x.pyc",
        "loose.pyc",
    )
    _assert_does_not_match(matcher, "pkg/lib.py", "pkg/lib.pyc.txt")


def test_mid_pattern_double_star_matches_nested_extensions():
    matcher = _globstar_matcher(["*/**/extensions/**/*"])
    _assert_matches(
        matcher,
        "a0_lcm/extensions/python/x.py",
        "a0_lcm/extensions/x.py",
        "a0_lcm/sub/extensions/python/pkg/y.py",
    )
    _assert_does_not_match(matcher, "a0_lcm/hooks.py", "hooks.py", "a0_lcm/extensions.txt")


def test_slashless_pattern_matches_basename_and_relative_path():
    matcher = _globstar_matcher(["*.py"])
    _assert_matches(matcher, "hooks.py", "pkg/x.py")
    _assert_does_not_match(matcher, "pkg/x.txt")


def test_literal_dots_in_patterns_are_escaped():
    matcher = _globstar_matcher(["*.py"])
    # An unescaped "." would make "*.py" accept any three-character name
    # ending in "py", e.g. "xpy".
    _assert_does_not_match(matcher, "xpy")
    _assert_matches(matcher, "x.py")


def test_observer_delivers_root_level_file_for_double_star_pattern(tmp_path):
    root = str(tmp_path / "watched")
    os.makedirs(root)
    watch_id = "globstar-integration-probe"
    delivered = []
    lock = threading.Lock()

    def handler(items):
        with lock:
            delivered.extend(items)

    watchdog_module.add_watchdog(
        watch_id,
        [root],
        patterns=["**/*.py"],
        debounce=0.05,
        handler=handler,
    )
    try:
        path = os.path.join(root, "root_level.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("x = 1\n")
        assert _wait_until(
            lambda: any(item[0] == path for item in list(delivered)),
            timeout=5.0,
        ), f"root-level .py file was never delivered: {delivered!r}"
    finally:
        watchdog_module.remove_watchdog(watch_id)


def test_plugin_toggle_character_class_matches():
    """The production toggle pattern is ``.toggle-[01]``; classes must be honored."""
    from helpers.plugins import TOGGLE_FILE_PATTERN

    matcher = watchdog_module._compile_matcher(
        "/tmp/root", ["*/" + TOGGLE_FILE_PATTERN], watchdog_module._DEFAULT_IGNORE_PATTERNS
    )
    assert matcher("/tmp/root/a0_x/.toggle-0") is True
    assert matcher("/tmp/root/a0_x/.toggle-1") is True
    assert matcher("/tmp/root/a0_x/.toggle-2") is False
    assert matcher("/tmp/root/a0_x/.toggle-a") is False


def test_negated_and_range_character_classes():
    matcher = watchdog_module._compile_matcher(
        "/tmp/root", ["f[!0].txt", "g[a-c].txt"], watchdog_module._DEFAULT_IGNORE_PATTERNS
    )
    assert matcher("/tmp/root/f1.txt") is True
    assert matcher("/tmp/root/f0.txt") is False
    assert matcher("/tmp/root/gb.txt") is True
    assert matcher("/tmp/root/gz.txt") is False


def test_malformed_character_class_is_literal():
    matcher = watchdog_module._compile_matcher(
        "/tmp/root", ["h[]x"], watchdog_module._DEFAULT_IGNORE_PATTERNS
    )
    assert matcher("/tmp/root/h[]x") is True


def test_caret_is_a_literal_in_character_classes():
    """fnmatch semantics: only ``!`` negates; ``^`` is a literal caret."""
    matcher = watchdog_module._compile_matcher(
        "/tmp/root", ["c[^a].txt"], watchdog_module._DEFAULT_IGNORE_PATTERNS
    )
    assert matcher("/tmp/root/c^.txt") is True
    assert matcher("/tmp/root/ca.txt") is True
    assert matcher("/tmp/root/cb.txt") is False


def test_bang_still_negates_character_classes():
    matcher = watchdog_module._compile_matcher(
        "/tmp/root", ["c[!a].txt"], watchdog_module._DEFAULT_IGNORE_PATTERNS
    )
    assert matcher("/tmp/root/cb.txt") is True
    assert matcher("/tmp/root/c^.txt") is True
    assert matcher("/tmp/root/ca.txt") is False


def test_empty_class_is_literal_and_caret_only_class_is_a_caret():
    assert watchdog_module._glob_to_regex("h[]x").fullmatch("h[]x")
    assert watchdog_module._glob_to_regex("h[^]x").fullmatch("h^x")


def _capture_registrations(monkeypatch, module, function_name):
    """Record what a production ``register_*`` function really registers."""
    captured = []
    original = watchdog_module.add_watchdog

    def fake_add_watchdog(*args, **kwargs):
        watch_id = kwargs.get("id", args[0] if args else None)
        roots = kwargs.get("roots", args[1] if len(args) > 1 else None)
        patterns = kwargs.get("patterns", args[2] if len(args) > 2 else None)
        captured.append(
            {
                "id": watch_id,
                "roots": list(roots or []),
                "patterns": None if patterns is None else list(patterns),
            }
        )

    monkeypatch.setattr(watchdog_module, "add_watchdog", fake_add_watchdog)
    try:
        getattr(module, function_name)()
    finally:
        monkeypatch.setattr(watchdog_module, "add_watchdog", original)
    return captured


def _plugin_registrations(monkeypatch):
    from helpers import plugins as plugins_module

    captured = _capture_registrations(monkeypatch, plugins_module, "register_watchdogs")
    by_id = {entry["id"]: entry for entry in captured}
    assert set(by_id) == {"plugins_roots", "plugins_projects", "plugins_agents"}, captured
    return by_id


def test_captured_plugin_root_watchdog_matches_plugin_files(monkeypatch):
    entry = _plugin_registrations(monkeypatch)["plugins_roots"]
    matcher = watchdog_module._compile_matcher(
        "/tmp/plugins", entry["patterns"], watchdog_module._DEFAULT_IGNORE_PATTERNS
    )
    for relative in (
        "a0_x/hooks.py",
        "a0_x/.toggle-0",
        "a0_x/.toggle-1",
        "a0_x/extensions/python/x.py",
        "a0_x/extensions/python/init_a0/end/_x.py",
    ):
        assert matcher(f"/tmp/plugins/{relative}") is True, relative
    for relative in ("a0_x/tools/t.py", "a0_x/.toggle-2"):
        assert matcher(f"/tmp/plugins/{relative}") is False, relative


def test_captured_project_plugin_watchdog_matches_overrides(monkeypatch):
    entry = _plugin_registrations(monkeypatch)["plugins_projects"]
    matcher = watchdog_module._compile_matcher(
        "/tmp/projects", entry["patterns"], watchdog_module._DEFAULT_IGNORE_PATTERNS
    )
    for relative in (
        "Agentic/.a0proj/plugins/a0_x/hooks.py",
        "Agentic/.a0proj/plugins/a0_x/.toggle-1",
        "Agentic/.a0proj/plugins/a0_x/extensions/python/x.py",
        "Agentic/.a0proj/agents/writer/plugins/a0_x/hooks.py",
        "Agentic/.a0proj/agents/writer/plugins/a0_x/.toggle-0",
        "Agentic/.a0proj/agents/writer/plugins/a0_x/extensions/python/x.py",
    ):
        assert matcher(f"/tmp/projects/{relative}") is True, relative
    for relative in ("Agentic/.a0proj/plugins/a0_x/tools/t.py", "Agentic/.a0proj/plugins/a0_x/.toggle-2"):
        assert matcher(f"/tmp/projects/{relative}") is False, relative


def test_captured_agent_plugin_watchdog_matches_overrides(monkeypatch):
    entry = _plugin_registrations(monkeypatch)["plugins_agents"]
    matcher = watchdog_module._compile_matcher(
        "/tmp/agents", entry["patterns"], watchdog_module._DEFAULT_IGNORE_PATTERNS
    )
    for relative in (
        "writer/plugins/a0_x/hooks.py",
        "writer/plugins/a0_x/.toggle-0",
        "writer/plugins/a0_x/extensions/python/x.py",
    ):
        assert matcher(f"/tmp/agents/{relative}") is True, relative
    assert matcher("/tmp/agents/writer/tools/t.py") is False


def test_captured_project_patterns_keep_the_plugin_directory_segment(monkeypatch):
    """Dropping the trailing ``*/`` silently stops hook/toggle live reload."""
    from helpers import projects as projects_module

    meta = projects_module.PROJECT_META_DIR
    patterns = _plugin_registrations(monkeypatch)["plugins_projects"]["patterns"]
    for prefix in (f"*/{meta}/plugins/*/", f"*/{meta}/agents/*/plugins/*/"):
        for suffix in ("hooks.py", ".toggle-[01]", "**/extensions/**/*"):
            assert any(
                pattern == prefix + suffix for pattern in patterns
            ), f"missing {prefix + suffix!r} in {patterns!r}"

    drifted = [pattern.replace("plugins/*/", "plugins/") for pattern in patterns]
    assert drifted != patterns
    matcher = watchdog_module._compile_matcher(
        "/tmp/projects", drifted, watchdog_module._DEFAULT_IGNORE_PATTERNS
    )
    assert matcher(f"/tmp/projects/Agentic/{meta}/plugins/a0_x/hooks.py") is False
    assert matcher(f"/tmp/projects/Agentic/{meta}/plugins/a0_x/.toggle-1") is False


def test_captured_api_and_extension_watchdogs(monkeypatch):
    from helpers import api as api_module
    from helpers import extension as extension_module

    api_captured = _capture_registrations(monkeypatch, api_module, "register_watchdogs")
    assert len(api_captured) == 1, api_captured
    api_entry = api_captured[0]
    assert api_entry["patterns"] == ["*.py"]
    api_matcher = watchdog_module._compile_matcher(
        "/tmp/api", api_entry["patterns"], watchdog_module._DEFAULT_IGNORE_PATTERNS
    )
    assert api_matcher("/tmp/api/handlers.py") is True
    assert api_matcher("/tmp/api/sub/handlers.py") is True
    assert api_matcher("/tmp/api/handlers.txt") is False

    ext_captured = _capture_registrations(
        monkeypatch, extension_module, "register_extensions_watchdogs"
    )
    ext_by_id = {entry["id"]: entry for entry in ext_captured}
    assert set(ext_by_id) == {"extensions_base", "extensions_projects", "extensions_agents"}, (
        ext_captured
    )
    project_matcher = watchdog_module._compile_matcher(
        "/tmp/projects",
        ext_by_id["extensions_projects"]["patterns"],
        watchdog_module._DEFAULT_IGNORE_PATTERNS,
    )
    assert project_matcher("/tmp/projects/Agentic/.a0proj/extensions/python/x.py") is True
    agent_matcher = watchdog_module._compile_matcher(
        "/tmp/agents",
        ext_by_id["extensions_agents"]["patterns"],
        watchdog_module._DEFAULT_IGNORE_PATTERNS,
    )
    assert agent_matcher("/tmp/agents/writer/extensions/python/x.py") is True
    # extensions_base registers without patterns, i.e. the "**/*" default.
    assert ext_by_id["extensions_base"]["patterns"] is None

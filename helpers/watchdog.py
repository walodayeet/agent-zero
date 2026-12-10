from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Literal, cast
from watchdog.observers import Observer as _WatchdogObserver


class _DispatchHandler:
    def __init__(self, registry: "_WatchRegistry", scheduled_root: str):
        self.registry = registry
        self.scheduled_root = scheduled_root

    def dispatch(self, event: Any):
        self.registry.dispatch(self.scheduled_root, event)


WatchEvent = Literal["create", "modify", "delete", "move", "close_write"]
WatchEvents = Literal["all"] | list[WatchEvent | str] | set[WatchEvent | str]
WatchItem = list[str]
WatchHandler = Callable[[list[WatchItem]], None]
PatternMatcher = Callable[[str], bool]

_DEFAULT_PATTERNS = ["**/*"]
_DEFAULT_IGNORE_PATTERNS = [
    "**/__pycache__",
    "**/__pycache__/*",
    "**/*.pyc",
    "**/*.pyo",
]
_DEFAULT_EVENTS: frozenset[WatchEvent] = frozenset(["create", "modify", "delete", "move", "close_write"])
_EVENT_ALIASES: dict[str, WatchEvent] = {
    "create": "create",
    "created": "create",
    "closed": "close_write",
    "close_write": "close_write",
    "modify": "modify",
    "modified": "modify",
    "delete": "delete",
    "deleted": "delete",
    "move": "move",
    "moved": "move",
}


@dataclass(frozen=True)
class _Watch:
    id: str
    root: str
    root_with_sep: str
    patterns: list[str]
    ignore_patterns: list[str]
    matcher: PatternMatcher
    events: frozenset[WatchEvent]
    debounce: float
    handler: WatchHandler


@dataclass
class _PendingBatch:
    items_by_path: dict[str, WatchItem]
    timer: threading.Timer | None = None


class _WatchRegistry:
    def __init__(self):
        self._lock = threading.RLock()
        # Serializes every mutation of the observer itself (start, schedule,
        # unschedule_all, stop, join). Ordering invariant: _observer_lock may be
        # held while taking _lock for a short snapshot, never the reverse.
        # dispatch_events runs on the emitter thread and needs _lock, so holding
        # _lock across unschedule_all()/schedule() deadlocks against the emitter.
        # Reentrant so a locked helper can be reached from another one.
        self._observer_lock = threading.RLock()
        self._observer: Any = None
        self._watches: dict[str, _Watch] = {}
        self._watch_ids_by_group: dict[str, set[str]] = {}
        self._scheduled_roots: set[str] = set()
        self._refreshing = False
        self._refresh_requested = False
        self._pending_batches: dict[str, _PendingBatch] = {}
        # Every zero-debounce delivery timer, mapped to the watch id it belongs
        # to. Batch timers stay owned by their _PendingBatch, so a timer appears
        # in exactly one place. Guarded by _lock.
        self._delivery_timers: dict[threading.Timer, str] = {}

    def add(
        self,
        id: str,
        roots: list[str],
        patterns: list[str] | None,
        ignore_patterns: list[str] | None,
        events: WatchEvents,
        debounce: float,
        handler: WatchHandler,
    ) -> None:
        self._ensure_watchdog_available()
        normalized_roots = _normalize_roots(roots)
        normalized_patterns = _normalize_patterns(patterns)
        normalized_ignore_patterns = _normalize_patterns(
            ignore_patterns, default=_DEFAULT_IGNORE_PATTERNS
        )
        normalized_events = _normalize_events(events)
        normalized_debounce = _normalize_debounce(debounce)
        watch_ids = [id] if len(normalized_roots) == 1 else [f"{id}:{index}" for index in range(len(normalized_roots))]
        watches = {
            watch_id: _Watch(
                id=watch_id,
                root=normalized_root,
                root_with_sep=normalized_root + os.sep,
                patterns=normalized_patterns,
                ignore_patterns=normalized_ignore_patterns,
                matcher=_compile_matcher(
                    normalized_root,
                    normalized_patterns,
                    normalized_ignore_patterns,
                ),
                events=normalized_events,
                debounce=normalized_debounce,
                handler=handler,
            )
            for watch_id, normalized_root in zip(watch_ids, normalized_roots)
        }
        with self._lock:
            previous_watch_ids = self._watch_ids_by_group.pop(id, set())
            for watch_id in previous_watch_ids:
                self._watches.pop(watch_id, None)
                pending = self._pending_batches.pop(watch_id, None)
                if pending and pending.timer:
                    pending.timer.cancel()
                self._cancel_delivery_timers_locked({watch_id})
            self._watches.update(watches)
            self._watch_ids_by_group[id] = set(watches)
        self._request_refresh()

    def remove(self, id: str) -> bool:
        with self._lock:
            watch_ids = self._watch_ids_by_group.pop(id, {id})
            removed = False
            for watch_id in watch_ids:
                removed = self._watches.pop(watch_id, None) is not None or removed
                pending = self._pending_batches.pop(watch_id, None)
                if pending and pending.timer:
                    pending.timer.cancel()
            self._cancel_delivery_timers_locked(watch_ids)
        if removed:
            self._request_refresh()
        return removed

    def clear(self) -> None:
        with self._lock:
            self._watches.clear()
            self._watch_ids_by_group.clear()
            pending_batches = list(self._pending_batches.values())
            self._pending_batches.clear()
            delivery_timers = self._take_delivery_timers_locked()
        for pending in pending_batches:
            if pending.timer:
                pending.timer.cancel()
        for timer in delivery_timers:
            timer.cancel()
        self._refresh_observer()

    def start(self) -> None:
        with self._observer_lock:
            with self._lock:
                observer = self._observer
            if observer is None:
                observer = self._create_observer()
                with self._lock:
                    self._observer = observer
            if observer.is_alive():
                return
            observer.start()

    def stop(self) -> None:
        with self._lock:
            delivery_timers = self._take_delivery_timers_locked()
        for timer in delivery_timers:
            timer.cancel()
        self._stop_observer()

    def dispatch(self, scheduled_root: str, event: Any) -> None:
        event_type = _map_event_type(str(getattr(event, "event_type", "")))
        if event_type is None:
            return
        if bool(getattr(event, "is_synthetic", False)):
            return
        paths: list[str] = []
        src_path = getattr(event, "src_path", None)
        if isinstance(src_path, str) and src_path:
            paths.append(os.path.abspath(src_path))
        dest_path = getattr(event, "dest_path", None)
        if event_type == "move" and isinstance(dest_path, str) and dest_path:
            paths.append(os.path.abspath(dest_path))
        with self._lock:
            watches = list(self._watches.values())
        for path in paths:
            if not _is_same_or_nested(path, scheduled_root):
                continue
            for watch in watches:
                if event_type not in watch.events:
                    continue
                if not _is_under_watch(path, watch):
                    continue
                if not watch.matcher(path):
                    continue
                self._queue_event(watch, path, event_type)

    def _ensure_watchdog_available(self) -> None:
        return None

    def _queue_event(self, watch: _Watch, path: str, event_type: WatchEvent) -> None:
        item: WatchItem = [path, event_type]
        if watch.debounce <= 0:
            # Handlers may call add/remove/clear, which takes _observer_lock
            # while another thread holds it across unschedule_all() waiting for
            # this dispatch to return. A zero-delay timer keeps one delivery per
            # event without ever running the handler on the emitter thread.
            self._start_delivery_timer(watch, item)
            return
        with self._lock:
            pending = self._pending_batches.get(watch.id)
            if pending is None:
                pending = _PendingBatch(items_by_path={})
                self._pending_batches[watch.id] = pending
            pending.items_by_path[path] = item
            timer = pending.timer
            if timer:
                timer.cancel()
            pending.timer = self._start_timer(
                watch.debounce, self._flush_watch_batch, (watch.id,)
            )

    @staticmethod
    def _start_timer(
        delay: float, callback: Callable[..., None], args: tuple[Any, ...]
    ) -> threading.Timer:
        timer = threading.Timer(delay, callback, args=args)
        timer.daemon = True
        timer.start()
        return timer

    def _start_delivery_timer(self, watch: _Watch, item: WatchItem) -> None:
        # Registered before start() so a zero delay can never run the delivery
        # ahead of the tracking entry (which would leak a finished timer).
        timer: threading.Timer

        def deliver() -> None:
            self._deliver_watch_event(timer, watch, item)

        timer = threading.Timer(0.0, deliver)
        timer.daemon = True
        with self._lock:
            self._delivery_timers[timer] = watch.id
        try:
            timer.start()
        except RuntimeError:
            # No OS thread available: drop the timer instead of failing the
            # emitter thread, and keep the registry free of dead entries.
            with self._lock:
                self._delivery_timers.pop(timer, None)

    def _deliver_watch_event(
        self, timer: threading.Timer, watch: _Watch, item: WatchItem
    ) -> None:
        with self._lock:
            self._delivery_timers.pop(timer, None)
            # Re-check at fire time: remove/clear/stop may have landed after the
            # event was queued, and add() may have replaced this watch with a
            # new object under the same id. Identity, not equality, so a stale
            # delivery never reaches a re-added watch's handler.
            if self._watches.get(watch.id) is not watch:
                return
        watch.handler([item])

    def _cancel_delivery_timers_locked(self, watch_ids: Iterable[str]) -> None:
        # Callers must hold _lock. timer.cancel() only sets the timer's finished
        # event, so it never blocks while the lock is held. Cancellation wins only
        # while the delivery has not yet taken _lock for its identity re-check; a
        # delivery already past that check has started and cannot be recalled
        # (inherent for debounce=0, which delivers as soon as possible).
        ids = set(watch_ids)
        if not ids:
            return
        for timer, watch_id in list(self._delivery_timers.items()):
            if watch_id in ids:
                self._delivery_timers.pop(timer, None)
                timer.cancel()

    def _take_delivery_timers_locked(self) -> list[threading.Timer]:
        # Callers must hold _lock; cancellation happens after the lock drops.
        timers = list(self._delivery_timers)
        self._delivery_timers.clear()
        return timers

    def _flush_watch_batch(self, watch_id: str) -> None:
        items: list[WatchItem] = []
        handler: WatchHandler | None = None
        with self._lock:
            watch = self._watches.get(watch_id)
            pending = self._pending_batches.pop(watch_id, None)
            if watch is None or pending is None:
                return
            if pending.timer:
                pending.timer.cancel()
            items = list(pending.items_by_path.values())
            handler = watch.handler
        if items:
            handler(items)

    def _request_refresh(self) -> None:
        """Schedule a refresh without blocking a dispatch that refreshes now.

        A watch handler can register another root while an observer callback is
        running inside another thread's refresh; waiting for `_observer_lock`
        there deadlocks the refresh against itself. Defer to the refreshing
        thread instead and let its loop observe the new watch set.
        """
        with self._lock:
            if self._refreshing:
                self._refresh_requested = True
                return
        self._refresh_observer()

    def _refresh_observer(self) -> None:
        # Snapshot under _lock only while holding _observer_lock, so no other
        # thread can observe the observer as mutated by a different watcher set;
        # any concurrent add/remove queues its own refresh behind this lock.
        with self._observer_lock:
            with self._lock:
                self._refreshing = True
            try:
                while True:
                    with self._lock:
                        watches = list(self._watches.values())
                        scheduled_roots = set(self._scheduled_roots)
                    target_roots = _covering_roots(watch.root for watch in watches)
                    if not target_roots:
                        self._stop_observer_locked()
                        return
                    observer = self._observer
                    if observer is None:
                        observer = self._create_observer()
                        with self._lock:
                            self._observer = observer
                        observer.start()
                    if target_roots != scheduled_roots:
                        observer = cast(Any, observer)
                        observer.unschedule_all()
                        # Record the empty state BEFORE rescheduling: if schedule()
                        # raises (inotify watch limit) the observer really is empty,
                        # and leaving the old set in place would make a later
                        # refresh that happens to compute the same target
                        # early-return with nothing scheduled - live reload
                        # silently dead for the whole process.
                        with self._lock:
                            self._scheduled_roots = set()
                        scheduled: set[str] = set()
                        try:
                            for root in target_roots:
                                observer.schedule(_DispatchHandler(self, root), root, recursive=True)
                                scheduled.add(root)
                        finally:
                            with self._lock:
                                self._scheduled_roots = set(scheduled)
                    with self._lock:
                        if not self._refresh_requested:
                            return
                        self._refresh_requested = False
            finally:
                with self._lock:
                    self._refreshing = False

    def _stop_observer(self) -> None:
        with self._observer_lock:
            self._stop_observer_locked()

    def _stop_observer_locked(self) -> None:
        # Callers must hold _observer_lock; every observer mutation goes through
        # this or _refresh_observer so start/schedule/stop/join never interleave.
        with self._lock:
            observer = self._observer
            self._observer = None
            self._scheduled_roots = set()
        if observer is None:
            return
        observer.unschedule_all()
        observer.stop()
        observer.join()

    def _create_observer(self) -> Any:
        observer = cast(Any, _WatchdogObserver())
        return observer


def _normalize_root(root: str) -> str:
    normalized = os.path.abspath(os.path.normpath(root))
    if not os.path.exists(normalized):
        os.makedirs(normalized, exist_ok=True)
    if not os.path.isdir(normalized):
        raise NotADirectoryError(normalized)
    return normalized


def _normalize_roots(roots: list[str]) -> list[str]:
    normalized = list(dict.fromkeys(_normalize_root(item) for item in roots))
    if not normalized:
        raise ValueError("roots must not be empty")
    return normalized


def _normalize_patterns(
    patterns: list[str] | None,
    default: list[str] | None = None,
) -> list[str]:
    default = default or _DEFAULT_PATTERNS
    if not patterns:
        return list(default)
    normalized = [pattern.strip().replace("\\", "/") for pattern in patterns if pattern and pattern.strip()]
    return normalized or default


def _normalize_events(events: WatchEvents) -> frozenset[WatchEvent]:
    if events == "all":
        return _DEFAULT_EVENTS
    normalized: set[WatchEvent] = set()
    for event in events:
        mapped = _map_event_type(str(event))
        if mapped is None:
            raise ValueError(f"Unsupported watch event: {event}")
        normalized.add(mapped)
    return frozenset(normalized) if normalized else _DEFAULT_EVENTS


def _map_event_type(event_type: str) -> WatchEvent | None:
    return _EVENT_ALIASES.get(event_type.lower())


def _normalize_debounce(debounce: float) -> float:
    if debounce < 0:
        raise ValueError("debounce must be >= 0")
    return debounce


def _covering_roots(roots: Iterable[str]) -> set[str]:
    ordered = sorted(set(roots), key=lambda root: (len(root), root))
    covered: set[str] = set()
    for root in ordered:
        if any(_is_same_or_nested(root, parent) for parent in covered):
            continue
        covered.add(root)
    return covered


def _is_same_or_nested(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def _is_under_watch(path: str, watch: _Watch) -> bool:
    return path == watch.root or path.startswith(watch.root_with_sep)


def _compile_matcher(
    root: str,
    patterns: list[str],
    ignore_patterns: list[str],
) -> PatternMatcher:
    include_matcher = _compile_single_matcher(root, patterns)
    ignore_matcher = _compile_single_matcher(root, ignore_patterns)

    def matches(path: str) -> bool:
        return include_matcher(path) and not ignore_matcher(path)

    return matches


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a bash-globstar pattern into an anchored regex.

    ``**/`` matches zero or more leading or mid-path directories, a ``**`` that
    forms a whole segment matches anything (separators included), ``*`` and
    ``?`` stay inside one path segment, and every other character is literal.
    """
    parts: list[str] = []
    index = 0
    length = len(pattern)
    while index < length:
        char = pattern[index]
        if char == "*":
            if pattern.startswith("**", index):
                followed_by_slash = index + 2 < length and pattern[index + 2] == "/"
                at_segment_start = index == 0 or pattern[index - 1] == "/"
                if followed_by_slash:
                    parts.append("(?:[^/]+/)*")
                    index += 3
                    continue
                if index + 2 == length and at_segment_start:
                    parts.append(".*")
                    index += 2
                    continue
            parts.append("[^/]*")
            index += 1
            continue
        if char == "?":
            parts.append("[^/]")
            index += 1
            continue
        if char == "[":
            # fnmatch-style character class, e.g. the plugin toggle pattern
            # ".toggle-[01]". A missing "]" keeps "[" literal.
            close = pattern.find("]", index + 1)
            if close != -1:
                body = pattern[index + 1:close]
                # fnmatch semantics: only "!" negates a class. A leading "^"
                # is a literal caret and must stay one inside the regex class.
                negate = body.startswith("!")
                if negate:
                    body = body[1:]
                if body:
                    body = body.replace("\\", "\\\\")
                    if not negate and body.startswith("^"):
                        body = "\\" + body
                    parts.append("[" + ("^" if negate else "") + body + "]")
                    index = close + 1
                    continue
            # Malformed or empty class ("[]"): fall through and keep "[" literal.
        parts.append(re.escape(char))
        index += 1
    try:
        return re.compile("".join(parts) + r"\Z")
    except re.error:
        # An unparseable class/range degrades to a literal pattern instead of
        # taking the whole watch registration down.
        return re.compile(re.escape(pattern) + r"\Z")


def _compile_single_matcher(root: str, patterns: list[str]) -> PatternMatcher:
    if not patterns or patterns == _DEFAULT_PATTERNS:
        return lambda path: True

    if any(pattern in {"**", "**/*", "*"} for pattern in patterns):
        return lambda path: True

    relative_matchers = [_glob_to_regex(pattern) for pattern in patterns if "/" in pattern]
    name_matchers = [
        _glob_to_regex(pattern)
        for pattern in patterns
        if "/" not in pattern and pattern not in {"**", "**/*", "*"}
    ]

    def matches(path: str) -> bool:
        relative = os.path.relpath(path, root).replace("\\", "/")
        if relative == ".":
            relative = ""
        name = os.path.basename(path)

        for matcher in relative_matchers:
            if relative and matcher.fullmatch(relative):
                return True
        for matcher in name_matchers:
            if matcher.fullmatch(name):
                return True
            if relative and matcher.fullmatch(relative):
                return True
        return False

    return matches


_registry = _WatchRegistry()
_registry.start()


def add_watchdog(
    id: str,
    roots: list[str],
    patterns: list[str] | None = None,
    ignore_patterns: list[str] | None = None,
    events: WatchEvents = "all",
    debounce: float = 0.01,
    handler: WatchHandler | None = None,
) -> None:
    if handler is None:
        raise ValueError("handler is required")
    _registry.add(
        id=id,
        roots=roots,
        patterns=patterns,
        ignore_patterns=ignore_patterns,
        events=events,
        debounce=debounce,
        handler=handler,
    )


def remove_watchdog(id: str) -> bool:
    return _registry.remove(id)


def clear_watchdogs() -> None:
    _registry.clear()


def start_watchdog_daemon() -> None:
    _registry.start()


def stop_watchdog_daemon() -> None:
    _registry.stop()


__all__ = [
    "WatchEvent",
    "WatchEvents",
    "WatchItem",
    "WatchHandler",
    "add_watchdog",
    "remove_watchdog",
    "clear_watchdogs",
    "start_watchdog_daemon",
    "stop_watchdog_daemon",
]


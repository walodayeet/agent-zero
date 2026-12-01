"""In-process typed event bus for plugins.

Plugins and core code publish named events; subscribers run synchronously in
priority order (higher first, registration order within a priority). A failing
subscriber never reaches the publisher: the exception is captured in that
callback's result entry so one broken plugin cannot break a turn.

Publishing from inside a handler is queued and drained after the current
publish finishes, so a handler that re-publishes cannot recurse without bound.
Chains deeper than :data:`MAX_DEPTH` are dropped with an error entry.

Publishing from a user plugin is gated by ``events.publish`` via
:mod:`helpers.plugin_capabilities`; unattributed (framework) callers stay
allowed.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable

from helpers import plugin_capabilities

MAX_DEPTH = 5
CAPABILITY = "events.publish"
BUS = "<bus>"

Handler = Callable[[dict[str, Any]], Any]


@dataclass(slots=True)
class _Subscription:
    plugin: str
    event: str
    callback: Handler
    priority: int
    order: int


_Subscribers = dict[str, list[_Subscription]]

_LOCK = threading.RLock()
_SUBSCRIBERS: _Subscribers = {}
_COUNTER = 0
_PUBLISH = threading.local()


def _next_order() -> int:
    global _COUNTER
    with _LOCK:
        _COUNTER += 1
        return _COUNTER


def _ordered(subs: list[_Subscription]) -> list[_Subscription]:
    return sorted(subs, key=lambda sub: (-sub.priority, sub.order))


def subscribe(
    event: str,
    callback: Handler,
    *,
    plugin: str,
    priority: int = 0,
) -> None:
    """Register *callback* for *event* on behalf of *plugin*."""
    if not isinstance(event, str) or not event.strip():
        raise ValueError("event must be a non-empty string")
    if not callable(callback):
        raise TypeError("callback must be callable")
    if not isinstance(plugin, str) or not plugin.strip():
        raise ValueError("plugin must be a non-empty string")
    subscription = _Subscription(
        plugin=plugin,
        event=event,
        callback=callback,
        priority=int(priority),
        order=_next_order(),
    )
    with _LOCK:
        _SUBSCRIBERS.setdefault(event, []).append(subscription)


def unsubscribe(plugin: str, event: str | None = None) -> int:
    """Drop *plugin*'s subscriptions (optionally only for *event*).

    Returns the number of subscriptions removed.
    """
    removed = 0
    with _LOCK:
        events = [event] if event is not None else list(_SUBSCRIBERS)
        for name in events:
            subs = _SUBSCRIBERS.get(name)
            if not subs:
                continue
            keep = [sub for sub in subs if sub.plugin != plugin]
            removed += len(subs) - len(keep)
            if keep:
                _SUBSCRIBERS[name] = keep
            else:
                _SUBSCRIBERS.pop(name, None)
    return removed


def list_subscribers() -> dict[str, list[dict[str, Any]]]:
    """Snapshot of the registry, in dispatch order."""
    with _LOCK:
        return {
            event: [
                {"plugin": sub.plugin, "priority": sub.priority}
                for sub in _ordered(subs)
            ]
            for event, subs in _SUBSCRIBERS.items()
            if subs
        }


def _gate(event: str) -> None:
    plugin = plugin_capabilities.caller_plugin()
    if not plugin:
        return
    plugin_capabilities.require(CAPABILITY, event)


def _error(name: str, error: str) -> dict[str, Any]:
    return {"plugin": name, "ok": False, "error": error}


def _dispatch(event: str, payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    with _LOCK:
        subs = _ordered(list(_SUBSCRIBERS.get(event, ())))
    results: list[dict[str, Any]] = []
    for sub in subs:
        data = dict(payload or {})
        try:
            value = sub.callback(data)
        except Exception as exc:  # a bad subscriber must not break the publisher
            results.append(_error(sub.plugin, f"{type(exc).__name__}: {exc}"))
        else:
            results.append({"plugin": sub.plugin, "ok": True, "value": value})
    return results


def publish(event: str, payload: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Deliver *event* to its subscribers and report each outcome.

    Returns ``[{plugin, ok, value|error}, ...]`` in dispatch order. Nested
    publishes are queued and their entries appended to the outermost result.
    """
    if not isinstance(event, str) or not event.strip():
        raise ValueError("event must be a non-empty string")
    _gate(event)

    depth = getattr(_PUBLISH, "depth", 0)
    if depth:
        if depth + 1 > MAX_DEPTH:
            entry = _error(BUS, f"publish depth limit {MAX_DEPTH} exceeded: {event}")
            _PUBLISH.queue.append((None, None, depth, entry))
            return [entry]
        queue = _PUBLISH.queue
        queue.append((event, payload, depth + 1, None))
        return []

    _PUBLISH.depth = 0
    _PUBLISH.queue = queue = [(event, payload, 1, None)]
    results: list[dict[str, Any]] = []
    try:
        while queue:
            name, data, chain, dropped = queue.pop(0)
            if dropped is not None:
                results.append(dropped)
                continue
            _PUBLISH.depth = chain
            results.extend(_dispatch(name, data))
    finally:
        _PUBLISH.depth = 0
        _PUBLISH.queue = None
    return results

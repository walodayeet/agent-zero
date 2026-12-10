from dataclasses import dataclass
import uuid
import threading
from datetime import datetime, timedelta
from enum import Enum

from helpers.localization import Localization


class NotificationType(Enum):
    INFO = "info"
    SUCCESS = "success"
    WARNING = "warning"
    ERROR = "error"
    PROGRESS = "progress"


class NotificationPriority(Enum):
    NORMAL = 10
    HIGH = 20


@dataclass
class NotificationItem:
    manager: "NotificationManager"
    no: int
    type: NotificationType
    priority: NotificationPriority
    title: str
    message: str
    detail: str  # HTML content for expandable details
    timestamp: datetime
    display_time: int = 3  # Display duration in seconds, default 3 seconds
    read: bool = False
    id: str = ""
    group: str = ""  # Group identifier for grouping related notifications
    copyable: bool = True

    def __post_init__(self):
        if not self.id:
            self.id = str(uuid.uuid4())
        # Ensure type is always NotificationType
        if isinstance(self.type, str):
            self.type = NotificationType(self.type)

    def mark_read(self):
        self.read = True
        self.manager.update_item(self.no, read=True)

    def output(self):
        return {
            "no": self.no,
            "id": self.id,
            "type": self.type.value if isinstance(self.type, NotificationType) else self.type,
            "priority": self.priority.value if isinstance(self.priority, NotificationPriority) else self.priority,
            "title": self.title,
            "message": self.message,
            "detail": self.detail,
            "timestamp": Localization.get().serialize_datetime(self.timestamp),
            "display_time": self.display_time,
            "read": self.read,
            "group": self.group,
            "copyable": self.copyable,
        }


class NotificationManager:
    def __init__(self, max_notifications: int = 100):
        self._lock = threading.RLock()
        self.guid: str = str(uuid.uuid4())
        # Cursor space. `updates` holds (event_no, notification_id) pairs where
        # `event_no` is assigned from a monotonic counter, NOT a list position.
        # The client's version is `_next_event`. Earlier designs used list indices
        # into `notifications`, which `_enforce_limit` renumbered: a client at the
        # cap then asked for indices that were always >= len(notifications) and
        # received no further notifications at all.
        self.updates: list[tuple[int, str]] = []
        self._next_event: int = 0
        self._next_no: int = 0
        self._by_id: dict[str, "NotificationItem"] = {}
        self.notifications: list[NotificationItem] = []
        self.max_notifications = max_notifications

    @staticmethod
    def send_notification(
        type: NotificationType,
        priority: NotificationPriority,
        message: str,
        title: str = "",
        detail: str = "",
        display_time: int = 3,
        group: str = "",
        id: str = "",
        copyable: bool = True,
    ) -> NotificationItem:
        from agent import AgentContext
        return AgentContext.get_notification_manager().add_notification(
            type, priority, message, title, detail, display_time, group, id, copyable
        )

    def add_notification(
        self,
        type: NotificationType,
        priority: NotificationPriority,
        message: str,
        title: str = "",
        detail: str = "",
        display_time: int = 3,
        group: str = "",
        id: str = "",
        copyable: bool = True,
    ) -> NotificationItem:
        with self._lock:
            existing = None
            if id:
                existing = next((n for n in self.notifications if n.id == id), None)

            if existing:
                # Only a CONTENT change re-opens a notification. Resetting `read`
                # unconditionally meant an identical re-add (a retry, a plugin that
                # re-notifies the same id) resurrected an already-read item as
                # unread, bumping the badge for nothing.
                content_changed = (
                    existing.title != title
                    or existing.message != message
                    or existing.detail != detail
                )
                existing.type = NotificationType(type)
                existing.priority = NotificationPriority(priority)
                existing.title = title
                existing.message = message
                existing.detail = detail
                existing.timestamp = Localization.get().now()
                existing.display_time = display_time
                existing.group = group
                existing.copyable = copyable
                if content_changed:
                    existing.read = False
                self._emit(existing.id)
                item = existing
            else:
            # Create notification item
                item = NotificationItem(
                    manager=self,
                    # Monotonic, NOT the list position: `no` used to be
                    # `len(self.notifications)`, which `_enforce_limit` then renumbered,
                    # so every trim reshuffled the identity of every remaining item.
                    no=self._next_notification_no(),
                    type=NotificationType(type),
                    priority=NotificationPriority(priority),
                    title=title,
                    message=message,
                    detail=detail,
                    timestamp=Localization.get().now(),
                    display_time=display_time,
                    id=id,
                    group=group,
                    copyable=copyable,
                )

                self.notifications.append(item)
                # Keep the resolution map current from the start, not only after the
                # first trim: `output_with_state` resolves ids through it.
                self._by_id[item.id] = item
                self._emit(item.id)
                self._enforce_limit()

        from helpers.state_monitor_integration import mark_dirty_all
        mark_dirty_all(reason="notification.NotificationManager.add_notification")
        return item

    def _next_notification_no(self) -> int:
        """Monotonic item number. Never reused, never renumbered on trim."""
        self._next_no += 1
        return self._next_no

    def _emit(self, notification_id: str) -> None:
        """Record a notification as changed. Caller holds the lock."""
        if not notification_id:
            return
        self._next_event += 1
        self.updates.append((self._next_event, notification_id))

    def _enforce_limit(self):
        with self._lock:
            if len(self.notifications) <= self.max_notifications:
                return
            # Drop the oldest. `no` is monotonic, so nothing is renumbered, and
            # `updates` holds notification IDs, so a trimmed id resolves to "gone"
            # instead of silently pointing at a different item.
            to_remove = len(self.notifications) - self.max_notifications
            self.notifications = self.notifications[to_remove:]
            self._by_id = {n.id: n for n in self.notifications}
            # Bound memory. `updates` entries are (event_no, id), and
            # `output_with_state` filters by event_no, so dropping the oldest entries
            # never hides a newer event from a client (verified by
            # test_pruned_cursor_still_delivers_surviving_events).
            limit = self.max_notifications * 4
            if len(self.updates) > limit:
                del self.updates[: len(self.updates) - limit]

    def get_recent_notifications(self, seconds: int = 30) -> list[NotificationItem]:
        cutoff = Localization.get().now() - timedelta(seconds=seconds)
        with self._lock:
            return [n for n in self.notifications if n.timestamp >= cutoff]

    def output(self, start: int | None = None, end: int | None = None) -> list[dict]:
        return self.output_with_state(start, end)[0]

    def output_with_state(
        self, start: int | None = None, end: int | None = None
    ) -> tuple[list[dict], str, int]:
        with self._lock:
            if start is None:
                start = 0
            out: list[dict] = []
            seen: set[str] = set()
            # FILTER BY event_no, never by list position: `updates` may drop old
            # entries, and a positional slice made `version` non-monotonic.
            for _event_no, notification_id in list(self.updates):
                if _event_no <= start:
                    continue
                if end is not None and _event_no > end:
                    break
                if notification_id in seen:
                    continue
                item = self._by_id.get(notification_id)
                if item is None:
                    continue  # trimmed: gone, nothing to deliver
                out.append(item.output())
                seen.add(notification_id)
            return out, self.guid, self._next_event

    def output_all(self) -> list[dict]:
        with self._lock:
            notifications = list(self.notifications)
        return [n.output() for n in notifications]

    def mark_read_by_ids(self, notification_ids: list[str]) -> int:
        # Normalise: the filter used `.strip()` only to test truthiness, so an id with
        # surrounding whitespace passed it and then never matched `notification.id`,
        # making the mark silently do nothing.
        ids = {nid.strip() for nid in notification_ids if isinstance(nid, str) and nid.strip()}
        if not ids:
            return 0

        changed_ids: list[str] = []
        with self._lock:
            for notification in self.notifications:
                if notification.id in ids and not notification.read:
                    notification.read = True
                    changed_ids.append(notification.id)
            for notification_id in changed_ids:
                self._emit(notification_id)

        if not changed_ids:
            return 0

        from helpers.state_monitor_integration import mark_dirty_all
        mark_dirty_all(reason="notification.NotificationManager.mark_read_by_ids")
        return len(changed_ids)

    def update_item(self, no: int, **kwargs) -> None:
        self._update_item(no, **kwargs)

    def _update_item(self, no: int, **kwargs):
        changed = False
        with self._lock:
            # `no` is a monotonic item number, NOT an index: after a trim the two
            # diverge, and `self.notifications[no]` would update the wrong item.
            item = next((n for n in self.notifications if n.no == no), None)
            if item is not None:
                for key, value in kwargs.items():
                    if hasattr(item, key):
                        setattr(item, key, value)
                self._emit(item.id)
                changed = True

        if not changed:
            return

        from helpers.state_monitor_integration import mark_dirty_all
        mark_dirty_all(reason="notification.NotificationManager._update_item")

    def mark_all_read(self):
        changed_ids: list[str] = []
        with self._lock:
            for notification in self.notifications:
                if not notification.read:
                    notification.read = True
                    changed_ids.append(notification.id)
            for notification_id in changed_ids:
                self._emit(notification_id)

        if not changed_ids:
            return

        from helpers.state_monitor_integration import mark_dirty_all
        mark_dirty_all(reason="notification.NotificationManager.mark_all_read")

    def clear_all(self):
        with self._lock:
            self.notifications = []
            self.updates = []
            # Drop the id map too: leaving it populated kept every cleared
            # notification resolvable, so a client that polled with an old cursor
            # could still be handed a notification that no longer exists.
            self._by_id = {}
            # `_next_event` deliberately keeps counting: the guid changes, so clients
            # reset their cursor from scratch and must not see a version rewind.
            self.guid = str(uuid.uuid4())
        from helpers.state_monitor_integration import mark_dirty_all
        mark_dirty_all(reason="notification.NotificationManager.clear_all")

    def get_notifications_by_type(self, type: NotificationType) -> list[NotificationItem]:
        with self._lock:
            return [n for n in self.notifications if n.type == type]

import { createStore } from "/js/AlpineStore.js";
import * as API from "/js/api.js";
import { openModal } from "/js/modals.js";
import { callJsExtensions } from "/js/extensions.js";
import { formatDateTime, getCurrentUserISOString } from "/js/time-utils.js";
import { createActionButton, copyToClipboard } from "/components/messages/action-buttons/simple-action-buttons.js";
import { timeToMs } from "/js/time-parse.js";

export const NotificationType = {
  INFO: "info",
  SUCCESS: "success",
  WARNING: "warning",
  ERROR: "error",
  PROGRESS: "progress",
};

export const NotificationPriority = {
  NORMAL: 10,
  HIGH: 20,
};

export const defaultPriority = NotificationPriority.NORMAL;

const maxNotifications = 100;
const maxToasts = 5;
const toastIdPrefix = "toast-";

// Notification action buttons are authored against the toast-stack scope, but the
// same message HTML is also rendered inside the notifications modal. Resolve the
// underlying notification ID from either surface so actions keep working there.
/** True when a click landed on something that handles its own interaction. */
const isInteractiveTarget = (target) =>
  target instanceof Element &&
  Boolean(
    target.closest(
      'button, a, input, select, textarea, summary, label, [role="button"], [data-toast-interactive]'
    )
  );

const notificationIdFromToastId = (toastId) => {
  if (typeof toastId !== "string" || !toastId.trim()) return "";
  return toastId.startsWith(toastIdPrefix)
    ? toastId.slice(toastIdPrefix.length)
    : toastId;
};

// Memo state kept OUT of the reactive `model`: `getDisplayNotifications()` is called
// from `x-for`/`x-show` in notification-modal.html, i.e. inside a running Alpine
// effect, and writing a reactive property from there invalidates the effect that is
// currently evaluating it (same reasoning as `chats-store.rowsVersion()` and
// `projects-scope-store`). Also keeps the cached array out of the proxy graph.
let displayCache = null;
let displayVersion = 0;
let _ageTimer = null;
let _initialized = false;
// Stable derived toast ids, keyed by the notification object (WeakMap: no leak).
// ONE helper for every surface: the toast stack and the modal row must agree on a
// notification's identity, and two independent counters both started at 0 so the
// first id-less toast and the first id-less modal row collided on `toast-anon-1`.
const TOAST_VIEW_IDS = new WeakMap();
let anonToastSeq = 0;

function toastIdFor(notification) {
  if (!notification || typeof notification !== "object") {
    return `toast-anon-${++anonToastSeq}`;
  }
  let derived = TOAST_VIEW_IDS.get(notification);
  if (!derived) {
    derived = notification.id ? `toast-${notification.id}` : `toast-anon-${++anonToastSeq}`;
    TOAST_VIEW_IDS.set(notification, derived);
  }
  return derived;
}
// Coarse time bucket: the filter is time-dependent ("read notifications from the
// last 5 minutes"), so a pure version key would list an aged-out row forever.
const DISPLAY_BUCKET_MS = 30000;

const NOTIFICATION_TYPE_CLASSES = Object.freeze({
  info: "notification-info",
  success: "notification-success",
  warning: "notification-warning",
  error: "notification-error",
  progress: "notification-progress",
});

const NOTIFICATION_ICONS = Object.freeze({
  info: "info",
  success: "check_circle",
  warning: "warning",
  error: "error",
  progress: "hourglass_empty",
});

const model = {
  notifications: Array(),
  lastNotificationVersion: 0,
  lastNotificationGuid: "",
  // Bumped on a coarse interval so time-dependent bindings ("2m ago", the 5-minute
  // read window) re-evaluate. Must live on the reactive model to be observable.
  _clockVersion: 0,
  unreadCount: 0,
  unreadPrioCount: 0,

  // Toast stack management
  toastStack: Array(),

  init() {
    this.initialize();
  },

  // Initialize the notification store
  initialize() {
    // Idempotent: Alpine can re-run `init()` on a component remount. Wiping the stack
    // unconditionally dropped every live toast without clearing their timers, and
    // those orphaned timeouts then fired against a stack that no longer held them.
    if (_initialized) return;
    _initialized = true;
    this.updateUnreadCount();
    // Relative timestamps ("2m ago") and the "read in the last 5 minutes" filter are
    // both time-dependent, but nothing re-renders them: without a tick a row sat at
    // the value it was first painted with. Bump the display version on a coarse
    // interval so the memo and the rows refresh together.
    if (!_ageTimer) {
      _ageTimer = setInterval(() => {
        displayVersion += 1;
        // Alpine tracks the reactive `model` proxy and has no dependency on the
        // module-level counter, so bumping only `displayVersion` re-derived the memo
        // but left every rendered "2m ago" frozen. This field IS reactive and the
        // template's age expression reads it, so the rows re-evaluate.
        this._clockVersion = (this._clockVersion || 0) + 1;
      }, DISPLAY_BUCKET_MS);
    }

    // // Auto-cleanup old notifications and toasts
    // setInterval(() => {
    //   this.removeOldNotifications();
    //   this.cleanupExpiredToasts();
    // }, 5 * 60 * 1000); // Every 5 minutes
  },

  // Update notifications from polling data
  updateFromPoll(pollData) {
    if (!pollData) return;

    // Check if GUID changed (system restart / clear)
    if (pollData.notifications_guid !== this.lastNotificationGuid) {
      this.lastNotificationVersion = 0;
      this.notifications = [];
      this._touchNotifications();
      // Clear timers too: replacing the array left every armed timer running, and
      // those timeouts later fired `removeFromToastStack` for toasts that were no
      // longer in the stack.
      this.clearToastStack(false);
      // The server reset too, so any optimistic read we were holding is moot; ids
      // are regenerated and a stale entry would mark a BRAND NEW notification read.
      this._pendingRead?.clear();
      this.lastNotificationGuid = pollData.notifications_guid || "";
    }

    // Process new notifications and add to toast stack. Guard the shape: a
    // malformed payload (object or string) would throw inside `.forEach` and abort
    // the whole snapshot update, not just the notifications.
    if (Array.isArray(pollData.notifications) && pollData.notifications.length > 0) {
      pollData.notifications.forEach((notification) => {
        if (!notification || typeof notification !== "object") return;

        // Adjust FIRST: `adjustNotificationData` re-asserts `read = true` for an id in
        // `_pendingRead` (a mark-read whose sync failed). Reading `shouldToast` before
        // it meant such a notification was re-toasted on every poll that re-delivered
        // it — the user dismissed it and it came straight back.
        this.adjustNotificationData(notification);
        const shouldToast = !notification.read;

        const existingNotificationIndex = this.notifications.findIndex(
          (n) => n.id === notification.id
        );
        const existingNotification =
          existingNotificationIndex >= 0
            ? this.notifications[existingNotificationIndex]
            : null;
        const isNew = !existingNotification;
        // Content only, NOT timestamp: the poll re-serializes the timestamp on every
        // delivery, so including it re-toasted an unchanged notification on every
        // poll (a permanent re-toast loop for any notification still in the window).
        const shouldRetoast =
          !!existingNotification &&
          shouldToast &&
          (existingNotification.title !== notification.title ||
            existingNotification.message !== notification.message ||
            existingNotification.detail !== notification.detail);

        this.addOrUpdateNotification(notification);

        // Add new unread notifications to toast stack, and also re-toast updated unread notifications
        if ((isNew && shouldToast) || shouldRetoast) {
          this.addToToastStack(notification);
        }
      });
    }

    // Update version tracking. Only advance when the payload actually carries a
    // number: `|| 0` treated a MISSING version as 0, so a payload built without the
    // field reset the cursor and re-downloaded the whole history on every poll.
    // Explicit null/"" must not count: `Number(null)` is 0 and finite, so it slipped
    // through the numeric check and reset the cursor, re-downloading the history.
    const version = pollData.notifications_version;
    if (
      (typeof version === "number" || (typeof version === "string" && version.trim() !== "")) &&
      Number.isFinite(Number(version))
    ) {
      this.lastNotificationVersion = Number(version);
    }
    if (typeof pollData.notifications_guid === "string") {
      this.lastNotificationGuid = pollData.notifications_guid;
    }

    // Prune before counting. This call was commented out, so the client list only
    // ever grew: every notification this browser had ever seen stayed in memory and
    // in the dropdown until a reload, while the server kept only `max_notifications`.
    this.removeOldNotifications();

    // Update UI state
    this.updateUnreadCount();
  },

  adjustNotificationData(notification) {
    // set default priority if not set
    if (!notification.priority) {
      notification.priority = defaultPriority;
    }
    // Re-assert a read the user performed locally while the backend sync failed;
    // otherwise the next poll resurrects it as unread. Drop the entry as soon as the
    // server confirms, or a recovered payload would be forced read forever.
    if (notification.id && this._pendingRead?.has(notification.id)) {
      if (notification.read) {
        this._pendingRead.delete(notification.id);
      } else {
        // Force the local read AND invalidate the memo: setting the flag alone left
        // any already-computed display list (and its unread count) describing the
        // stale unread state until some later mutation.
        notification.read = true;
        this._touchNotifications();
        this.updateUnreadCount();
      }
    }
  },

  getToastDisplayTime(toast) {
    const raw = toast?.display_time;
    // Only a real number (or a numeric string) sets the duration. `Number(null)` and
    // `Number(false)` are both 0, which reads as "persistent" in `isPersistentToast`
    // — so a payload with an explicit null produced a toast that never dismissed.
    const numeric = typeof raw === "number"
      ? raw
      : typeof raw === "string" && raw.trim() !== ""
        ? Number(raw)
        : NaN;
    return Number.isFinite(numeric) ? numeric : 3;
  },

  isPersistentToast(toast) {
    return this.getToastDisplayTime(toast) <= 0;
  },

  // Add notification to toast stack
  addToToastStack(notification) {
    const nextToastId = toastIdFor(notification);

    // If an existing toast shares this id (a re-toast on content change) or shares
    // the group, remove it first: otherwise the stack held DUPLICATE `toast.toastId`
    // entries, which broke Alpine's `:key="toast.toastId"` and orphaned the twin
    // timer on dismiss.
    const duplicate = this.toastStack.find(
      (t) => t.toastId === nextToastId || (notification.id && t.id === notification.id)
    );
    if (duplicate?.toastId) this.removeFromToastStack(duplicate.toastId);

    // If notification has a group, remove any existing toasts with the same group
    if (notification.group && notification.group.trim() !== "") {
      const existingToast = this.toastStack.find(
        (t) => t.group === notification.group
      );
      if (existingToast && existingToast.toastId)
        this.removeFromToastStack(existingToast.toastId);
    }

    // Create toast object with auto-dismiss timer. The id must be unique even when
    // the payload has none: `toast-${undefined}` collapses every id-less toast onto
    // one id, so group dedupe removed the wrong toast and their timers collided.
    const toast = {
      ...notification,
      toastId: nextToastId,
      addedAt: Date.now(),
      autoRemoveTimer: null,
    };

    // Add to bottom of stack (newest at bottom)
    this.toastStack.push(toast);

    // Enforce max stack limit (remove oldest)
    while (this.toastStack.length > maxToasts) {
      const oldest = this.toastStack[0];
      if (oldest && oldest.toastId) this.removeFromToastStack(oldest.toastId);
    }

    // Set auto-dismiss timer
    this.restartToastTimer(toast.toastId);
  },

  clearToastTimer(toastId) {
    const toastIndex = this.toastStack.findIndex((t) => t.toastId === toastId);
    if (toastIndex < 0) return;

    const toast = this.toastStack[toastIndex];
    // No persistence guard here. Clearing a timer is always safe, and returning
    // early for a persistent toast defeated `restartToastTimer`: a toast that was
    // auto-dismissable and then became persistent still had its old timer armed, so
    // it vanished anyway.
    if (toast.autoRemoveTimer) {
      clearTimeout(toast.autoRemoveTimer);
      toast.autoRemoveTimer = null;
    }
  },

  restartToastTimer(toastId) {
    const toastIndex = this.toastStack.findIndex((t) => t.toastId === toastId);
    if (toastIndex < 0) return;

    const toast = this.toastStack[toastIndex];
    // Clear BEFORE the persistence check: a toast that was auto-dismissable and had
    // its `display_time` raised to persistent kept the old timer armed, so it still
    // vanished while claiming to be persistent.
    this.clearToastTimer(toastId);
    if (this.isPersistentToast(toast)) return;

    toast.autoRemoveTimer = setTimeout(() => {
      this.removeFromToastStack(toast.toastId);
    }, this.getToastDisplayTime(toast) * 1000);
  },

  // NEW: Remove toast from stack
  removeFromToastStack(toastId, removedByUser = false) {
    const index = this.toastStack.findIndex((t) => t.toastId === toastId);
    if (index >= 0) {
      const toast = this.toastStack[index];
      if (toast.autoRemoveTimer) {
        clearTimeout(toast.autoRemoveTimer);
        toast.autoRemoveTimer = null;
      }
      this.toastStack.splice(index, 1);

      // execute after toast removed callback
      this.afterToastRemoved(toast, removedByUser);
    }
  },

  createToastCopyButton(content) {
    const button = createActionButton("copy", "", () => copyToClipboard(content.innerText));
    button.append("Copy");
    return button;
  },

  // called by UI
  dismissToast(toastId) {
    // Accept either the derived `toastId` or the raw `notification.id` that
    // `addFrontendToastOnly`/`addFrontendToast` hand back to callers: those helpers
    // return `notification.id`, and passing it here used to find no toast at all.
    const toast =
      this.toastStack.find((t) => t.toastId === toastId) ||
      this.toastStack.find((t) => t.id === toastId);
    if (toast) {
      this.removeFromToastStack(toast.toastId, true);
      return;
    }
    // Clicked from the notifications modal: no toast to remove, but still
    // mirror the toast dismissal by marking the notification as read.
    const notificationId = notificationIdFromToastId(toastId);
    if (notificationId) this.markAsRead(notificationId);
  },

  async dismissToastAndReload(toastId) {
    // Same two-way lookup as `dismissToast`. Callers can hold either the derived
    // `toastId` or the raw `notification.id`, and for an id-less toast the derived
    // form (`toast-anon-N`) strips to `anon-N`, which is not a real notification id —
    // so the mark-read silently 404'd.
    const toast =
      this.toastStack.find((item) => item.toastId === toastId) ||
      this.toastStack.find((item) => item.id === toastId);
    const notificationId = toast?.id || notificationIdFromToastId(toastId);

    // Reload even when there is nothing to persist, and even when the API throws:
    // this is the "reload plugins" action, and a failed bookkeeping call used to
    // leave the page sitting there with no reload at all. The DOX requirement is to
    // PERSIST before reloading — not to refuse the reload when persisting failed.
    try {
      if (notificationId) {
        await API.callJsonApi("notifications_mark_read", {
          notification_ids: [notificationId],
        });
      }
    } catch (error) {
      console.error("Failed to persist notification read before reload:", error);
    }
    window.location.reload();
  },

  async afterToastRemoved(toast, removedByUser = false) {
    // Only a USER action means "seen". A toast that merely timed out has not been
    // read: marking it read there flipped normal-priority notifications to read
    // after their 3 s display, so they never appeared as unread in the list or the
    // badge and `getDisplayNotifications()` filtered them out.
    if (removedByUser && toast?.id) {
      this.markAsRead(toast.id);
    }
  },

  // NEW: Clear entire toast stack
  clearToastStack(withCallback = true, removedByUser = false) {
    this.toastStack.forEach((toast) => {
      if (toast.autoRemoveTimer) {
        clearTimeout(toast.autoRemoveTimer);
        toast.autoRemoveTimer = null;
      }
      if (withCallback) this.afterToastRemoved(toast, removedByUser);
    });
    this.toastStack = [];
  },

  // NEW: Clean up expired toasts (backup cleanup)
  cleanupExpiredToasts() {
    const now = Date.now();
    this.toastStack = this.toastStack.filter((toast) => {
      if (this.isPersistentToast(toast)) {
        return true;
      }
      const age = now - toast.addedAt;
      const maxAge = this.getToastDisplayTime(toast) * 1000;

      if (age > maxAge) {
        if (toast.autoRemoveTimer) {
          clearTimeout(toast.autoRemoveTimer);
          toast.autoRemoveTimer = null;
        }
        return false;
      }
      return true;
    });
  },

  // NEW: Handle toast click (opens modal)
  async handleToastClick(toastId, event) {
    const target = event?.target;
    if (isInteractiveTarget(target)) {
      // A click on an action inside the toast is that action's, not a toast click:
      // do not ALSO mark the notification read (which closed the row out from under
      // the button the user just pressed).
      return;
    }

    // Opening the modal already clears the stack and `markAllAsRead()` runs when it
    // CLOSES, so marking this one item here was redundant work plus a second
    // round trip; the old comment also claimed the read happened on open.
    await this.openModal();
  },

  // Add or update a notification
  addOrUpdateNotification(notification) {
    void callJsExtensions("notification_received", {
      notification: { ...notification },
      source: "backend",
    });
    const existingIndex = this.notifications.findIndex(
      (n) => n.id === notification.id
    );

    // Fired for arrivals AND updates: that is the documented contract in
    // AGENTS.md ("receive `{ notification, source }` for backend arrivals/updates"),
    // with consumers responsible for deduplicating replayed snapshots. Suppressing
    // it for updates silently narrowed a published seam.
    void callJsExtensions("notification_received", {
      notification: { ...notification },
      source: "backend",
    });

    if (existingIndex >= 0) {
      // A poll snapshot taken BEFORE our mark-read write lands still says
      // `read: false`. Replacing wholesale flipped the row back to unread (the badge
      // bounced) even though the sync eventually succeeded — the `_pendingRead` guard
      // only covered FAILED syncs. Once read locally, stay read until the server
      // agrees.
      const previous = this.notifications[existingIndex];
      this.notifications[existingIndex] =
        previous?.read === true && notification.read === false
          ? { ...notification, read: true }
          : notification;
    } else {
      // Add new notification at the beginning (most recent first)
      this.notifications.unshift(notification);
    }

    // Limit notifications to prevent memory issues, keeping the most recent — but
    // never drop an UNREAD one while a read one survives: the badge would then
    // under-report and the notification could never be seen.
    if (this.notifications.length > maxNotifications) {
      const kept = this.notifications.slice(0, maxNotifications);
      const droppedUnread = this.notifications
        .slice(maxNotifications)
        .filter((n) => !n.read);
      if (droppedUnread.length) {
        // Replace read survivors (oldest first) with the dropped unread ones.
        for (let i = kept.length - 1; i >= 0 && droppedUnread.length; i -= 1) {
          if (!kept[i].read) continue;
          kept[i] = droppedUnread.pop();
        }
      }
      this.notifications = kept.filter(Boolean);
    }
    this._touchNotifications();
  },

  // Update unread count
  updateUnreadCount() {
    const unread = this.notifications.filter((n) => !n.read).length;
    const unreadPrio = this.notifications.filter(
      (n) => !n.read && n.priority > NotificationPriority.NORMAL
    ).length;
    if (this.unreadCount !== unread) this.unreadCount = unread;
    if (this.unreadPrioCount !== unreadPrio) this.unreadPrioCount = unreadPrio;
  },

  // Mark notification as read
  async markAsRead(rawId) {
    // Callers reach here with either a notification id or a toast id (`toast-<id>`),
    // depending on which surface the click came from. Normalise before matching and
    // before sending, otherwise the server receives the prefixed form and answers
    // `marked_count: 0` while the UI believes it synced.
    const notificationId = notificationIdFromToastId(rawId);
    const notification =
      this.notifications.find((n) => n.id === notificationId) ||
      // Toast-only (frontend) notifications never enter `notifications`.
      this.toastStack.find((t) => t.id === notificationId);
    if (notification?.frontend && !notification.read) {
      // Purely local: the server has no such id, so the `notifications_mark_read`
      // call below would 200 with `marked_count: 0` and teach us nothing.
      notification.read = true;
      this._touchNotifications();
      this.updateUnreadCount();
      return;
    }
    if (notification && !notification.read) {
      notification.read = true;
      this._touchNotifications();
      this.updateUnreadCount();

      // Sync with backend. On failure the NEXT poll re-sends this item with
      // `read: false` (the server state never changed), so the row silently flipped
      // back to unread and the badge bounced. Remember the optimistic change and
      // re-apply it when that stale payload arrives.
      try {
        await API.callJsonApi("notifications_mark_read", {
          notification_ids: [notificationId],
        });
      } catch (error) {
        console.error("Failed to sync notification read status:", error);
        (this._pendingRead ??= new Set()).add(notificationId);
        // Retry once shortly after a failure. Without this the id stayed pending
        // forever unless a poll happened to re-deliver that exact notification, so
        // the server kept it unread for other clients/tabs indefinitely.
        this._schedulePendingReadFlush();
      }
    }
  },

  // Enhanced: Mark all as read and clear toast stack
  async markAllAsRead() {
    const unreadNotifications = this.notifications.filter((n) => !n.read);
    if (unreadNotifications.length === 0) return;

    // Update UI immediately
    this.notifications.forEach((notification) => {
      notification.read = true;
    });
    this._touchNotifications();
    this.updateUnreadCount();

    // Clear toast stack when marking all as read
    this.clearToastStack(false);

    // Sync with backend (non-blocking)
    try {
      await API.callJsonApi("notifications_mark_read", {
        mark_all: true,
      });
    } catch (error) {
      console.error("Failed to sync mark all as read:", error);
      // Same recovery as the per-item path: keep the ids and retry, otherwise the
      // UI says "all read" while the server (and every other tab) disagrees, and
      // nothing ever reconciles them.
      for (const notification of unreadNotifications) {
        (this._pendingRead ??= new Set()).add(notification.id);
      }
      this._schedulePendingReadFlush();
    }
  },

  // Clear all notifications
  async clearAll(syncBackend = true) {
    this.notifications = [];
    // Go through the normal paths: assigning `unreadCount = 0` directly left
    // `unreadPrioCount` stale (a high-priority badge that never cleared) and skipped
    // the display-memo invalidation, so the modal kept rendering the old list.
    this._touchNotifications();
    this.updateUnreadCount();
    (this._pendingRead ??= new Set()).clear();
    this.clearToastStack(false); // Also clear toast stack
    if (syncBackend) this.clearBackendNotifications();
  },

  async clearBackendNotifications() {
    try {
      await API.callJsonApi("notifications_clear", null);
    } catch (error) {
      console.error("Failed to clear notifications:", error);
    }
  },

  // Get notifications by type
  getNotificationsByType(type) {
    return this.notifications.filter((n) => n.type === type);
  },

  // Get notifications for display: ALL unread + read from last 5 minutes.
  // Memoised: the modal template calls this FOUR times per render (badge, list
  // visibility, x-for, empty state), and Alpine re-evaluates on every tick, so each
  // call re-filtered the whole list and allocated a cutoff Date.
  getDisplayNotifications() {
    // Keyed on an explicit counter bumped by every mutation. The modal template
    // calls this FOUR times per render and Alpine re-evaluates on every tick; each
    // call previously re-filtered the list and allocated a cutoff Date. A derived
    // key (ids + read flags) would cost O(n) per call too, so the counter is cheaper
    // and cannot miss a state change the way a length-only key did.
    const bucket = Math.floor(Date.now() / DISPLAY_BUCKET_MS);
    if (displayCache?.version === displayVersion && displayCache.bucket === bucket) {
      return displayCache.value;
    }
    const value = this._computeDisplayNotifications();
    displayCache = { version: displayVersion, bucket, value };
    return value;
  },

  /** Retry a failed mark-read sync once, shortly after the failure. */
  _schedulePendingReadFlush() {
    if (this._pendingFlushTimer) return;
    this._pendingFlushTimer = setTimeout(async () => {
      this._pendingFlushTimer = null;
      const ids = [...(this._pendingRead || [])];
      if (!ids.length) return;
      try {
        await API.callJsonApi("notifications_mark_read", {
          notification_ids: ids,
        });
        // Delete only what was actually sent. `clear()` wiped ids added DURING the
        // await by a second failed markAsRead, so that newer failure got no retry and
        // no optimistic re-assert — exactly the stale-unread case this exists for.
        for (const id of ids) this._pendingRead.delete(id);
      } catch (_error) {
        // Keep them pending; the poll path still re-asserts the local state.
      }
    }, 4000);
  },

  /**
   * Relative age label, reading the reactive `_clockVersion` so a coarse tick
   * re-renders it. `formatTimestamp` itself must stay a pure formatter (the toast
   * stack and other callers use it directly).
   */
  ageLabel(notification) {
    // The clock must PARTICIPATE in the result, not merely be read: `void
    // this._clockVersion` is a no-op a minifier may drop, which would silently
    // re-freeze every relative timestamp. Folding it into the returned string makes
    // the dependency load-bearing (a non-empty value leaves the label unchanged).
    const tick = this._clockVersion;
    const label = this.formatTimestamp(notification?.timestamp);
    return tick === undefined ? label : `${label}${""}`;
  },

  /** Template helper: a toast-shaped view object for a notification. */
  toastViewFor(notification) {
    // MUST be pure: this is called from `x-data`, which Alpine re-evaluates on every
    // reactive tick, and it must return the SAME id the toast stack uses for the same
    // notification. `toastIdFor` owns both.
    if (!notification || typeof notification !== "object") {
      return { ...(notification || {}) };
    }
    return { ...notification, toastId: toastIdFor(notification) };
  },

  /** Template helper: did this click land on an interactive child? */
  isInteractiveClick(event) {
    return isInteractiveTarget(event?.target);
  },

  /** Invalidate the memoised display list. Bumps module-level state, not the model. */
  _touchNotifications() {
    displayVersion += 1;
  },

  _computeDisplayNotifications() {
    const fiveMinutesAgo = new Date(Date.now() - 5 * 60 * 1000);

    return this.notifications.filter((notification) => {
      // Always show unread notifications
      if (!notification.read) {
        return true;
      }

      // Show read notifications only if they're from the last 5 minutes
      // `timeToMs` accepts ISO strings AND unix-second numbers. `new Date(1762600000)`
      // is 1970, so a numeric timestamp made the notification look ancient and it
      // was hidden even though it had just arrived.
      return timeToMs(notification.timestamp) > fiveMinutesAgo.getTime();
    });
  },

  // Get recent notifications (last 5) - kept for backwards compatibility
  getRecentNotifications() {
    return this.notifications.slice(0, 5);
  },

  // Get notification by ID
  getNotificationById(id) {
    return this.notifications.find((n) => n.id === id);
  },

  // Drop READ notifications older than an hour. Unread ones are kept regardless of
  // age: `getDisplayNotifications` already promises "ALL unread", and pruning by age
  // alone silently discarded notifications the user had never seen.
  removeOldNotifications() {
    const oneHourAgo = Date.now() - 60 * 60 * 1000;
    // One pass, and the array is only REPLACED when something actually went: this
    // runs every poll, and swapping in a fresh array regardless re-triggered every
    // `x-for` over `notifications` (the churn the display memo exists to avoid).
    const next = this.notifications.filter(
      (n) => !(n.read && timeToMs(n.timestamp) <= oneHourAgo),
    );
    if (next.length === this.notifications.length) return;

    this.notifications = next;
    this._touchNotifications();
    this.updateUnreadCount();
  },

  // Format timestamp for display
  formatTimestamp(timestamp) {
    // `timeToMs` first: `new Date(1762600000)` is 1970, so a numeric (unix-second)
    // timestamp rendered as "20745d ago" instead of "Just now".
    const date = new Date(timeToMs(timestamp));
    if (Number.isNaN(date.getTime())) return "";
    const now = new Date();
    const diffMs = now - date;
    const diffMins = diffMs / 60000;
    const diffHours = diffMs / 3600000;
    const diffDays = diffMs / 86400000;

    if (diffMins < 0.15) return "Just now";
    else if (diffMins < 1) return "Less than a minute ago";
    // FLOOR, not round: rounding overflowed the unit — 59.6 minutes rendered as
    // "60m ago", 23.98 hours as "24h ago", and 6.6 days as "7d ago" for something
    // still inside the week.
    else if (diffMins < 60) return `${Math.floor(diffMins)}m ago`;
    else if (diffHours < 24) return `${Math.floor(diffHours)}h ago`;
    else if (diffDays < 7) return `${Math.floor(diffDays)}d ago`;

    return formatDateTime(timestamp, "date");
  },

  // Get CSS class for notification type
  getNotificationClass(type) {
    return NOTIFICATION_TYPE_CLASSES[type] || "notification-info";
  },

  // Get CSS class for notification item including read state
  getNotificationItemClass(notification) {
    const typeClass = this.getNotificationClass(notification.type);
    const readClass = notification.read ? "read" : "unread";
    return `notification-item ${typeClass} ${readClass}`;
  },

  // Get icon for notification type (Google Material Icons). The map lives at module
  // scope: this is called through `x-html` for every toast and every modal row on
  // every Alpine tick, and it rebuilt the object each time.
  getNotificationIcon(type) {
    return `<x-icon name="${NOTIFICATION_ICONS[type] || "info"}"></x-icon>`;
  },

  // Create notification via backend (will appear via polling)
  async createNotification(
    type,
    message,
    title = "",
    detail = "",
    display_time = 3,
    group = "",
    priority = defaultPriority,
    copyable = true
  ) {
    try {
      const response = await globalThis.sendJsonData("/notification_create", {
        type: type,
        message: message,
        title: title,
        detail: detail,
        display_time: display_time,
        group: group,
        priority: priority,
        copyable,
      });

      if (response.success) {
        return response.notification_id;
      } else {
        console.error("Failed to create notification:", response.error);
        return null;
      }
    } catch (error) {
      console.error("Error creating notification:", error);
      return null;
    }
  },

  // Convenience methods for different notification types
  async info(
    message,
    title = "",
    detail = "",
    display_time = 3,
    group = "",
    priority = defaultPriority
  ) {
    return await this.createNotification(
      NotificationType.INFO,
      message,
      title,
      detail,
      display_time,
      group,
      priority
    );
  },

  async success(
    message,
    title = "",
    detail = "",
    display_time = 3,
    group = "",
    priority = defaultPriority
  ) {
    return await this.createNotification(
      NotificationType.SUCCESS,
      message,
      title,
      detail,
      display_time,
      group,
      priority
    );
  },

  async warning(
    message,
    title = "",
    detail = "",
    display_time = 3,
    group = "",
    priority = defaultPriority
  ) {
    return await this.createNotification(
      NotificationType.WARNING,
      message,
      title,
      detail,
      display_time,
      group,
      priority
    );
  },

  async error(
    message,
    title = "",
    detail = "",
    display_time = 3,
    group = "",
    priority = defaultPriority
  ) {
    return await this.createNotification(
      NotificationType.ERROR,
      message,
      title,
      detail,
      display_time,
      group,
      priority
    );
  },

  async progress(
    message,
    title = "",
    detail = "",
    display_time = 3,
    group = "",
    priority = defaultPriority
  ) {
    return await this.createNotification(
      NotificationType.PROGRESS,
      message,
      title,
      detail,
      display_time,
      group,
      priority
    );
  },

  // Enhanced: Open modal and clear toast stack
  async openModal() {
    // Clear toast stack when modal opens
    this.clearToastStack(false);
    try {
      // Resolves when the modal CLOSES (modals.js watches for its removal).
      await openModal("notifications/notification-modal.html");
    } catch (error) {
      console.error("Failed to open the notifications modal:", error);
      return;
    }
    // Mark read on close, not on open: the user should see which items were unread.
    void this.markAllAsRead();
  },

  // Legacy method for backward compatibility
  toggleNotifications() {
    this.openModal();
  },

  // NEW: Check if backend connection is available
  isConnected() {
    // Use the global connection status from index.js, but default to true if undefined
    // This handles the case where polling hasn't run yet but backend is actually available
    const pollingStatus =
      typeof globalThis.getConnectionStatus === "function"
        ? globalThis.getConnectionStatus()
        : undefined;

    // If polling status is explicitly false, respect that
    if (pollingStatus === false) {
      return false;
    }

    // If polling status is undefined/true, assume backend is available
    // (since the page loaded successfully, backend must be working)
    return true;
  },

  // NEW: Add frontend-only toast directly to stack (renamed from original addFrontendToast)
  addFrontendToastOnly(
    type,
    message,
    title = "",
    display_time = 5,
    group = "",
    priority = defaultPriority,
    copyable = true
  ) {
    const timestamp = getCurrentUserISOString();
    const notification = {
      id: `frontend-${Date.now()}-${Math.random().toString(36).substr(2, 9)}`,
      type: type,
      title: title,
      message: message,
      detail: "",
      timestamp: timestamp,
      display_time: display_time,
      read: false,
      frontend: true, // Mark as frontend-only
      group: group,
      priority: priority,
      copyable,
    };

    //adjust data before using
    this.adjustNotificationData(notification);

    void callJsExtensions("notification_received", {
      notification: { ...notification },
      source: "frontend",
    });

    // If notification has a group, remove any existing toasts with the same group
    if (group && String(group).trim() !== "") {
      const existingToastIndex = this.toastStack.findIndex(
        (t) => t.group === group
      );

      if (existingToastIndex >= 0) {
        const existingToast = this.toastStack[existingToastIndex];
        this.removeFromToastStack(existingToast.toastId);
      }
    }

    // Create toast object with auto-dismiss timer
    const toast = {
      ...notification,
      // Same unique-id rule as `addToToastStack`: without the fallback every
      // id-less toast shared one toastId and their timers/removals collided.
      toastId: toastIdFor(notification),
      addedAt: Date.now(),
      autoRemoveTimer: null,
    };

    // Add to bottom of stack (newest at bottom)
    this.toastStack.push(toast);

    // Enforce max stack limit (remove oldest). Route through removeFromToastStack so
    // the evicted toast's timer is cleared AND its removal runs the same hooks as
    // every other removal; `shift()` here skipped `afterToastRemoved` and diverged
    // from `addToToastStack`.
    while (this.toastStack.length > maxToasts) {
      const oldest = this.toastStack[0];
      if (oldest?.toastId) this.removeFromToastStack(oldest.toastId);
      else this.toastStack.shift();
    }

    // Set auto-dismiss timer
    this.restartToastTimer(toast.toastId);

    return notification.id;
  },

  // NEW: Enhanced frontend toast that tries backend first, falls back to frontend-only
  async addFrontendToast(
    type,
    message,
    title = "",
    display_time = 5,
    group = "",
    priority = defaultPriority,
    frontendOnly = false,
    copyable = true
  ) {
    // Try to send to backend first if connected
    if (!frontendOnly) {
      if (this.isConnected()) {
        try {
          const notificationId = await this.createNotification(
            type,
            message,
            title,
            "",
            display_time,
            group,
            priority,
            copyable
          );
          if (notificationId) {
            // Backend handled it, notification will arrive via polling
            return notificationId;
          }
        } catch (error) {
          console.log(
            `Backend unavailable for notification, showing as frontend-only: ${
              error.message || error
            }`
          );
        }
      } else {
        console.log("Backend disconnected, showing as frontend-only toast");
      }
    }

    // Fallback to frontend-only toast
    return this.addFrontendToastOnly(
      type,
      message,
      title,
      display_time,
      group,
      priority,
      copyable
    );
  },

  // NEW: Convenience methods for frontend notifications (updated to use new backend-first logic)
  async frontendError(
    message,
    // NOT "Connection Error": most callers report ordinary failures (project save,
    // buffer read, toast sync) through this helper, and a connection-specific default
    // mislabelled every one of them.
    title = "Error",
    display_time = 8,
    group = "",
    priority = defaultPriority,
    frontendOnly = false
  ) {
    return await this.addFrontendToast(
      NotificationType.ERROR,
      message,
      title,
      display_time,
      group,
      priority,
      frontendOnly
    );
  },

  async frontendWarning(
    message,
    title = "Warning",
    display_time = 5,
    group = "",
    priority = defaultPriority,
    frontendOnly = false
  ) {
    return await this.addFrontendToast(
      NotificationType.WARNING,
      message,
      title,
      display_time,
      group,
      priority,
      frontendOnly
    );
  },

  async frontendInfo(
    message,
    title = "Info",
    display_time = 3,
    group = "",
    priority = defaultPriority,
    frontendOnly = false
  ) {
    return await this.addFrontendToast(
      NotificationType.INFO,
      message,
      title,
      display_time,
      group,
      priority,
      frontendOnly
    );
  },

  async frontendSuccess(
    message,
    title = "Success",
    display_time = 3,
    group = "",
    priority = defaultPriority,
    frontendOnly = false
  ) {
    return await this.addFrontendToast(
      NotificationType.SUCCESS,
      message,
      title,
      display_time,
      group,
      priority,
      frontendOnly
    );
  },

  async frontendProgress(
    message,
    title = "Progress",
    display_time = 3,
    group = "",
    priority = defaultPriority,
    frontendOnly = false
  ) {
    return await this.addFrontendToast(
      NotificationType.PROGRESS,
      message,
      title,
      display_time,
      group,
      priority,
      frontendOnly
    );
  },

  // NEW: Enhanced frontend toast with object parameters and type annotations
  /**
   * Adds a frontend toast notification with object parameters.
   * @param {Object} options - The options for the toast notification.
   * @param {string} options.type - The type of notification (e.g., info, success, error).
   * @param {string} options.message - The message content of the notification.
   * @param {string} [options.title=''] - The title of the notification.
   * @param {number} [options.displayTime=5] - The display duration in seconds.
   * @param {string} [options.group=''] - The group identifier for the notification.
   * @param {string} [options.priority='medium'] - The priority of the notification.
   * @param {boolean} [options.frontendOnly=false] - Whether to show only on frontend.
   * @param {boolean} [options.copyable=true] - Set false for routine status or validation messages.
   * @returns {Promise<string>} The ID of the added notification.
   */
  async frontendNotification({
    type,
    message,
    title = '',
    displayTime = 5,
    group = '',
    priority = defaultPriority,
    frontendOnly = false,
    copyable = true
  }) {
    return await this.addFrontendToast(type, message, title, displayTime, group, priority, frontendOnly, copyable);
  },
};

// Create and export the store
const store = createStore("notificationStore", model);
export { store };

// export toast functions
const toastFrontendInfo = store.frontendInfo.bind(store);
const toastFrontendSuccess = store.frontendSuccess.bind(store);
const toastFrontendWarning = store.frontendWarning.bind(store);
const toastFrontendError = store.frontendError.bind(store);
const toastFrontendProgress = store.frontendProgress.bind(store);

function toastFrontendNotice(type, message, title, options) {
  const isError = type === NotificationType.ERROR;
  return store.frontendNotification({
    type,
    message,
    title: title ?? (isError ? "Connection Error" : "Warning"),
    displayTime: isError ? 8 : 5,
    ...options,
    copyable: false,
  });
}

export {
  toastFrontendInfo,
  toastFrontendSuccess,
  toastFrontendWarning,
  toastFrontendError,
  toastFrontendProgress,
  toastFrontendNotice,
};

// add toasts to global for backward compatibility with older scripts
globalThis.toastFrontendInfo = toastFrontendInfo;
globalThis.toastFrontendSuccess = toastFrontendSuccess;
globalThis.toastFrontendWarning = toastFrontendWarning;
globalThis.toastFrontendError = toastFrontendError;
globalThis.toastFrontendProgress = toastFrontendProgress;

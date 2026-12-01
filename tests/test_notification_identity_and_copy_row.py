"""Toast identity and copy-row visibility.

Two defects: three surfaces built `toastId` from two independent counters both
starting at 0, so the first id-less toast and the first id-less modal row collided;
and the copy row was created once and never hidden per the documented rule.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STORE = (ROOT / "webui/components/notifications/notification-store.js").read_text(
    encoding="utf-8"
)
STACK = (ROOT / "webui/components/notifications/notification-toast-stack.html").read_text(
    encoding="utf-8"
)


def test_one_helper_owns_toast_identity():
    # A single counter, memoised per notification object.
    assert STORE.count("function toastIdFor(notification) {") == 1
    assert "_toastSeq" not in STORE, "the second counter must be gone"
    helper = STORE.split("function toastIdFor(notification) {", 1)[1].split("\n}", 1)[0]
    assert "TOAST_VIEW_IDS.get(notification)" in helper
    assert "TOAST_VIEW_IDS.set(notification, derived)" in helper
    # All three surfaces route through it.
    assert "toastIdFor" in STORE.split("addToToastStack(notification) {", 1)[1].split("\n  },", 1)[0]
    assert "toastIdFor" in STORE.split("addFrontendToastOnly(", 1)[1].split("\n  },", 1)[0]
    assert "toastIdFor" in STORE.split("toastViewFor(notification) {", 1)[1].split("\n  },", 1)[0]


def test_copy_row_visibility_has_exactly_one_owner():
    """CSS owns the rule; there must be no second JS implementation.

    `AGENTS.md` requires hiding the copy row for success/info/progress and whenever
    the rendered content contains a button, following type/content changes. Live CSS
    selectors on the toast element already do that. A JS `x-effect` duplicate was
    added and then removed: it disagreed with the CSS (its selector included bare
    `<a>`, so a warning toast containing a URL lost its copy button).
    """
    css = STACK.split(".toast-actions {", 1)[1]
    rule = css.split("}", 1)[0] + css.split("}", 1)[1].split("}", 1)[0]
    assert ".toast-item.notification-success .toast-actions" in STACK
    assert ".toast-item.notification-info .toast-actions" in STACK
    assert ".toast-item.notification-progress .toast-actions" in STACK
    assert ".toast-body:has(.toast-content button) .toast-actions" in STACK

    # Exactly one mechanism: no JS duplicate.
    assert "syncToastCopyVisibility" not in STORE
    assert "syncToastCopyVisibility" not in STACK
    assert "x-effect=" not in STACK
    # The button is still built once.
    assert "createToastCopyButton($refs.content)" in STACK


def test_one_copy_of_the_identity_counter():
    assert "_toastSeq" not in STORE
    assert STORE.count("anonToastSeq") >= 2  # declared + used inside the helper


def test_local_read_survives_a_stale_poll_snapshot():
    """A snapshot taken before the mark-read write lands must not un-read the row."""
    body = STORE.split("if (existingIndex >= 0) {", 1)[1].split("} else {", 1)[0]
    assert "previous?.read === true && notification.read === false" in body
    assert "{ ...notification, read: true }" in body


def test_toast_stack_clearing_releases_timers():
    """Replacing the array left armed timers firing against dropped toasts."""
    # The guid-reset branch, from its opening condition to its closing brace.
    start = STORE.index("if (pollData.notifications_guid !== this.lastNotificationGuid) {")
    guid_block = STORE[start:].split("\n    }\n", 1)[0]
    assert "this.clearToastStack(false);" in guid_block
    assert "this.toastStack = [];" not in guid_block


def test_detail_panel_scrolls_instead_of_clipping():
    modal = (ROOT / "webui/components/notifications/notification-modal.html").read_text(
        encoding="utf-8"
    )
    detail_css = modal.split(".notification-detail {", 1)[1].split("}", 1)[0]
    assert "overflow-y: auto" in detail_css
    # No clipping: assert the declarations, not the explanatory prose.
    import re
    declarations = re.sub(r"/\*.*?\*/", "", detail_css, flags=re.S)
    assert "overflow: hidden" not in declarations
    assert "max-h-96" not in modal


def test_null_display_time_defaults_instead_of_going_permanent():
    """`Number(null)` is 0, which `isPersistentToast` treats as "never dismisses"."""
    body = STORE.split("getToastDisplayTime(toast) {", 1)[1].split("\n  },", 1)[0]
    assert 'typeof raw === "number"' in body
    assert 'typeof raw === "string" && raw.trim() !== ""' in body
    assert "Number.isFinite(numeric) ? numeric : 3" in body


def test_dismiss_accepts_the_id_the_frontend_helper_returns():
    body = STORE.split("dismissToast(toastId) {", 1)[1].split("\n  },", 1)[0]
    assert "this.toastStack.find((t) => t.toastId === toastId)" in body
    assert "this.toastStack.find((t) => t.id === toastId)" in body
    assert "this.removeFromToastStack(toast.toastId, true)" in body


def test_null_notifications_version_does_not_reset_the_cursor():
    body = STORE.split("const version = pollData.notifications_version;", 1)[1].split(
        "removeOldNotifications", 1
    )[0]
    assert 'typeof version === "number"' in body
    assert 'typeof version === "string" && version.trim() !== ""' in body


def test_prune_is_single_pass_and_assigns_only_on_change():
    body = STORE.split("removeOldNotifications() {", 1)[1].split("\n  },", 1)[0]
    assert "const next = this.notifications.filter(" in body
    assert "if (next.length === this.notifications.length) return;" in body
    assert "new Set(" not in body


def test_should_toast_is_computed_after_pending_read_is_reasserted():
    """A pending-read item must not be re-toasted on every poll.

    `adjustNotificationData` re-asserts `read = true`; reading `shouldToast` before it
    meant a dismiss-then-reappear loop for any failed mark-read.
    """
    body = STORE.split("pollData.notifications.forEach((notification) => {", 1)[1]
    order = body[: body.index("const shouldRetoast")]
    adjust_at = order.index("this.adjustNotificationData(notification);")
    should_at = order.index("const shouldToast = !notification.read;")
    assert adjust_at < should_at, "adjustNotificationData must run first"


def test_reload_lookup_accepts_both_id_shapes():
    body = STORE.split("async dismissToastAndReload(toastId) {", 1)[1].split(
        "const notificationId", 1
    )[0]
    assert "this.toastStack.find((item) => item.toastId === toastId)" in body
    assert "this.toastStack.find((item) => item.id === toastId)" in body


def test_frontend_error_is_not_titled_a_connection_error():
    """Most callers report ordinary failures through this helper."""
    body = STORE.split("async frontendError(", 1)[1].split(") {", 1)[0]
    assert 'title = "Error"' in body
    # The DEFAULT must not be connection-specific (the explanatory comment may name
    # the old value, so only the parameter default is asserted).
    assert 'title = "Connection Error"' not in body

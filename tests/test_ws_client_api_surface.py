import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _get_named_exports(source: str) -> set[str]:
    exports: set[str] = set()

    exports.update(re.findall(r"^export\s+function\s+([A-Za-z0-9_]+)\s*\(", source, flags=re.M))
    exports.update(re.findall(r"^export\s+const\s+([A-Za-z0-9_]+)\s*=", source, flags=re.M))
    exports.update(re.findall(r"^export\s+class\s+([A-Za-z0-9_]+)\s*[\{:]", source, flags=re.M))

    for m in re.findall(r"^export\s*\{([^}]+)\}\s*;?", source, flags=re.M):
        for item in m.split(","):
            item = item.strip()
            if not item:
                continue
            # Handle: `foo as bar`
            parts = item.split()
            if len(parts) >= 3 and parts[-2] == "as":
                exports.add(parts[-1])
            else:
                exports.add(parts[0])

    return exports


def test_websocket_js_exports_minimal_namespaced_api_surface() -> None:
    source = (PROJECT_ROOT / "webui" / "js" / "websocket.js").read_text(encoding="utf-8")
    exports = _get_named_exports(source)

    assert "createNamespacedClient" in exports
    assert "getNamespacedClient" in exports

    assert "broadcast" not in exports
    assert "requestAll" not in exports


def test_completed_state_push_cannot_overwrite_disconnected_mode() -> None:
    source = (
        PROJECT_ROOT / "webui" / "components" / "sync" / "sync-store.js"
    ).read_text(encoding="utf-8")

    apply_end = source.split("await applySnapshot(data.snapshot", 1)[1].split(
        'this._setMode(SYNC_MODES.HEALTHY, "push applied");', 1
    )[0]
    assert "if (!stateSocket.isConnected()) return;" in apply_end


def test_state_pushes_coalesce_without_losing_deltas_or_sequence_checks() -> None:
    if not shutil.which("node"):
        pytest.skip("Node.js is required for the state-push regression.")
    source = (
        PROJECT_ROOT / "webui" / "components" / "sync" / "sync-store.js"
    ).read_text(encoding="utf-8")
    source = re.sub(r"^import .*\n", "", source, flags=re.M)
    source = source.replace("export { store, SYNC_MODES };", "")
    message_window = (PROJECT_ROOT / "webui/js/message-window.js").read_text()
    notifications = (
        PROJECT_ROOT / "webui/components/notifications/notification-store.js"
    ).read_text()
    notifications = re.sub(r"^import .*\n", "", notifications, flags=re.M)
    # The harness strips every import, so any helper the store calls must be stubbed
    # here. This mirrors webui/js/time-parse.js.
    notifications = (
        "const createStore = (_name, model) => model;\n"
        "const API = {callJsonApi: async () => ({success: true})};\n"
        "globalThis.callJsExtensions = async () => {};\n"
        "const timeToMs = (value) => {\n"
        "  if (typeof value === 'number') return Number.isFinite(value) ? value : 0;\n"
        "  if (typeof value === 'string' && value.trim()) {\n"
        "    const numeric = Number(value.trim());\n"
        "    if (Number.isFinite(numeric)) return numeric;\n"
        "    const parsed = Date.parse(value);\n"
        "    return Number.isFinite(parsed) ? parsed : 0;\n"
        "  }\n"
        "  return 0;\n"
        "};\n"
        + notifications
    )
    script = """
const { default: assert } = await import('node:assert/strict');
const handlers = new Map();
let connected = true;
const socket = {
  addHandlers() {}, onConnect() {}, onDisconnect() {},
  on(name, handler) { handlers.set(name, handler); },
  isConnected: () => connected,
  request: async () => ({results: [{ok: true, data: {runtime_epoch: 'epoch', seq_base: 100}}]}),
};
const getNamespacedClient = () => socket;
// Alpine wraps nested plain objects on read; identity checks must use that wrapper.
const proxies = new WeakMap();
function reactive(value) {
  if (!value || Object.getPrototypeOf(value) !== Object.prototype) return value;
  if (!proxies.has(value)) proxies.set(value, new Proxy(value, {
    get(target, key) { return reactive(Reflect.get(target, key)); },
  }));
  return proxies.get(value);
}
const createStore = (_name, model) => reactive(model);
const chatTopStore = {};
const notificationStore = { toastStack: [] };
const buildStateRequestPayload = () => ({});
const resetMessageSyncState = () => {};
let cursorResets = 0;
const resetLogCursor = () => { cursorResets += 1; };
const Extensions = {};
const applied = [];
let release;
let applying = 0;
let notificationSink = null;
const applySnapshot = async (snapshot) => {
  assert.equal(++applying, 1, 'renders must remain serial');
  applied.push(snapshot);
  if (applied.length === 1) await new Promise(resolve => { release = resolve; });
  notificationSink?.updateFromPoll(snapshot);
  applying--;
  return { updated: true };
};
"""
    script += "\nconst { getMessageCacheKey } = await import('data:text/javascript,' + encodeURIComponent(" + json.dumps(message_window) + "));\n"
    script += "\nconst { store: notificationConsumer } = await import('data:text/javascript,' + encodeURIComponent(" + json.dumps(notifications) + "));\n"
    script += source
    script += """
await store.init();
const push = handlers.get('state_push');
function envelope(seq, overrides = {}, epoch = 'epoch') {
  return {data: {seq, runtime_epoch: epoch, snapshot: {
    context: 'chat', log_guid: 'log', log_version: seq,
    logs: [{no: 1, id: 'stream', type: 'agent', content: String(seq)}],
    contexts: null, tasks: null, notifications: [], notifications_guid: 'notifications',
    log_progress_active: true, ...overrides,
  }}};
}
push(envelope(101));
while (!release) await Promise.resolve();
const original = envelope(102, {
  logs: [{no: 2, id: 'tool', type: 'code_exe', content: 'done'}],
  contexts: [{id: 'chat'}, {id: 'other-agent', running: true}], tasks: [{id: 'task'}],
  notifications: [{id: 'n1', message: 'old'}, {id: 'n2', message: 'keep'}],
});
push(original);
for (let seq = 103; seq <= 200; seq++) push(envelope(seq));
push(envelope(201, {
  logs: [{no: 3, id: 'stream', type: 'response', content: 'finished'}],
  notifications: [{id: 'n1', message: 'new'}], log_progress_active: false,
}));
release();
await store._pushQueue;
assert.equal(applied.length, 2, 'resume must render one catch-up, not 100 obsolete states');
const latest = applied[1];
assert.equal(latest.log_version, 201);
assert.equal(latest.log_progress_active, false);
assert.deepEqual(latest.logs.map(log => [log.type, log.content]), [
  ['code_exe', 'done'], ['agent', '200'], ['response', 'finished'],
]);
assert.deepEqual(latest.contexts, original.data.snapshot.contexts);
assert.deepEqual(latest.tasks, [{id: 'task'}]);
assert.deepEqual(latest.notifications, [
  {id: 'n1', message: 'old'}, {id: 'n2', message: 'keep'}, {id: 'n1', message: 'new'},
]);
assert.equal(original.data.seq, 102, 'extension envelopes must not be mutated');
assert.equal(original.data.snapshot.logs.length, 1);
assert.equal(store.lastSeq, 201);
assert.equal(store._pendingPush, null, 'finished batches must leave no reactive pending envelope');

// A full log snapshot supersedes pending records; notification GUIDs reset independently.
push(envelope(202));
push(envelope(203, {logs: [{no: 0, type: 'user', content: 'full'}],
  notifications_guid: 'new-notifications', notifications: []}));
await store._pushQueue;
assert.deepEqual(applied.at(-1).logs, [{no: 0, type: 'user', content: 'full'}]);
assert.deepEqual(applied.at(-1).notifications, []);

// Context and log resets remain separate applications, with their original ordering.
push(envelope(204));
push(envelope(205, {context: 'other', log_guid: 'other-log'}));
push(envelope(206, {context: 'other', log_guid: 'reset-log'}));
await store._pushQueue;
assert.deepEqual(applied.slice(-3).map(s => [s.context, s.log_guid]),
  [['chat', 'log'], ['other', 'other-log'], ['other', 'reset-log']]);

let resyncs = 0;
store.sendStateRequest = async options => { assert.equal(options.forceFull, true); resyncs++; };
const count = applied.length;
push(envelope(208)); // Missing 207 must not be hidden by coalescing 208 and 209.
push(envelope(209));
await store._pushQueue;
assert.equal(resyncs, 1);
assert.equal(applied.length, count);
push(envelope(207, {}, 'restarted'));
await store._pushQueue;
assert.equal(resyncs, 2);
assert.equal(applied.length, count);

connected = false;
store.mode = SYNC_MODES.DISCONNECTED;
push(envelope(207));
await store._pushQueue;
assert.equal(store.mode, SYNC_MODES.DISCONNECTED);

// Notification order has side effects: replacing a grouped toast marks it read.
connected = true;
notificationSink = notificationConsumer;
const notification = (id, message, timestamp) => ({
  id, message, timestamp, group: 'job-status', read: false, display_time: 0, priority: 10,
});
const updates = [
  notification('job-a', 'A running', 1),
  notification('job-b', 'B running', 2),
  notification('job-a', 'A completed', 3),
];
for (const item of updates) notificationConsumer.updateFromPoll({
  notifications_guid: 'notifications', notifications: [{...item}],
});
const expectedToast = notificationConsumer.toastStack.map(item => item.message);
const expectedRead = notificationConsumer.notifications.map(item => [item.id, item.read]);
notificationConsumer.notifications = [];
notificationConsumer.toastStack = [];
for (let i = 0; i < updates.length; i++) {
  push(envelope(208 + i, {notifications: [{...updates[i]}]}));
}
await store._pushQueue;
assert.deepEqual(notificationConsumer.toastStack.map(item => item.message), expectedToast);
assert.deepEqual(notificationConsumer.notifications.map(item => [item.id, item.read]), expectedRead);
assert.deepEqual(expectedToast, ['A completed']);
assert.equal(notificationConsumer.notifications.find(item => item.id === 'job-a').read, false);
"""
    subprocess.run(["node", "--input-type=module"], input=script, check=True, text=True, timeout=15)


def test_message_layout_yield_finishes_when_browser_stops_animation_frames() -> None:
    if not shutil.which("node"):
        pytest.skip("Node.js is required for the layout-yield regression.")
    source = (PROJECT_ROOT / "webui/js/messages.js").read_text()
    helper = source[source.index("function nextAnimationFrame() {"):source.index("function appendToMessageGroup(")]
    script = """
import assert from 'node:assert/strict';
let frame, timer;
globalThis.requestAnimationFrame = callback => { frame = callback; return 1; };
globalThis.cancelAnimationFrame = id => { assert.equal(id, 1); frame = null; };
globalThis.setTimeout = callback => { timer = callback; return 2; };
globalThis.clearTimeout = id => { assert.equal(id, 2); timer = null; };
""" + helper + """
const background = nextAnimationFrame();
assert.equal(typeof timer, 'function', 'layout cannot depend on paint alone');
timer();
await background;
assert.equal(frame, null);
assert.equal(timer, null);
const foreground = nextAnimationFrame();
frame();
await foreground;
assert.equal(frame, null);
assert.equal(timer, null);
"""
    subprocess.run(["node", "--input-type=module"], input=script, check=True, text=True, timeout=15)


def test_partial_snapshot_retains_sidebar_collections_and_extension_shape() -> None:
    source = (PROJECT_ROOT / "webui" / "index.js").read_text(encoding="utf-8")
    request_builder = source.split(
        "export function buildStateRequestPayload", 1
    )[1].split("export async function applySnapshot", 1)[0]

    assert "collections_delta: true" in request_builder
    assert "const hasCollections =" in source
    assert "Array.isArray(snapshot.contexts) && Array.isArray(snapshot.tasks)" in source
    assert "snapshot: extensionSnapshot" in source
    assert "contexts: chatsStore.contexts" in source
    assert "tasks: tasksStore.tasks" in source
    assert "if (hasCollections)" in source
    assert "snapshot.contexts || []" not in source


def test_skipped_push_keeps_the_cursor_behind_and_forces_a_resync() -> None:
    """A push whose snapshot never reached the pane must not be claimed as painted.

    The server advances its own log cursor when it emits a push. If the client
    advances `lastSeq` for a snapshot that `applySnapshot` skipped (chat switch
    racing the push, deselect, extension skip), the rows the server already
    consumed are lost for good and the answer only shows up after a reload.
    """
    if not shutil.which("node"):
        pytest.skip("Node.js is required for the sync cursor regression.")
    source = (
        PROJECT_ROOT / "webui" / "components" / "sync" / "sync-store.js"
    ).read_text(encoding="utf-8")
    source = re.sub(r"^import .*\n", "", source, flags=re.M)
    source = source.replace("export { store, SYNC_MODES };", "")
    message_window = (PROJECT_ROOT / "webui/js/message-window.js").read_text()
    script = """
const { default: assert } = await import('node:assert/strict');
const handlers = new Map();
const socket = {
  addHandlers() {}, onConnect() {}, onDisconnect() {},
  on(name, handler) { handlers.set(name, handler); },
  isConnected: () => true,
  request: async () => ({results: [{ok: true, data: {runtime_epoch: 'epoch', seq_base: 1}}]}),
};
const getNamespacedClient = () => socket;
const createStore = (_name, model) => model;
const invalidateCsrfToken = () => {};
const chatTopStore = {};
const notificationStore = { toastStack: [], lastNotificationVersion: 0, updateFromPoll() {} };
const buildStateRequestPayload = () => ({});
let resets = 0;
const resetMessageSyncState = () => { resets++; };
let cursorResets = 0;
const resetLogCursor = () => { cursorResets += 1; };
const Extensions = {};
// Real shape of webui/index.js::applySnapshot: `skipped` means nothing rendered.
const applySnapshot = async (snapshot) =>
  snapshot.context === 'other' ? { updated: false, skipped: true } : { updated: true };
"""
    script += "\nconst { getMessageCacheKey } = await import('data:text/javascript,' + encodeURIComponent(" + json.dumps(message_window) + "));\n"
    script += source
    script += """
await store.init();
const push = handlers.get('state_push');
const envelope = (seq, context = 'chat') => ({data: {seq, runtime_epoch: 'epoch', snapshot: {
  context, log_guid: 'log', log_version: seq,
  logs: [{no: seq, id: 'stream', type: 'agent', content: String(seq)}],
  contexts: null, tasks: null, notifications: [], notifications_guid: 'notifications',
  log_progress_active: true,
}}});
let requests = 0;
store.sendStateRequest = async (options) => { assert.equal(options.forceFull, true); requests++; };

push(envelope(2));
await store._pushQueue;
assert.equal(store.lastSeq, 2, 'a rendered push advances the cursor');

// Same seq epoch, snapshot for another chat: nothing rendered, so nothing claimed.
push(envelope(3, 'other'));
await store._pushQueue;
assert.equal(store.lastSeq, 2, 'a skipped push must not advance the cursor');
assert.equal(cursorResets, 1, 'a skipped push drops the cursor, not the painted rows');
assert.equal(requests, 1, 'a skipped push asks for a full snapshot');

// The server keeps counting: the very next push must read as a gap, not as in-order.
push(envelope(4));
await store._pushQueue;
assert.equal(requests, 2, 'the following push is a seq gap and forces a resync');
assert.equal(store.lastSeq, 2);
// A fresh handshake resets the push sequence; an applied no-op still advances it.
store.lastSeq = 1;
push(envelope(2, 'chat'));
await store._pushQueue;
assert.equal(store.lastSeq, 2, 'an applied no-op snapshot still advances the push cursor');
"""
    subprocess.run(["node", "--input-type=module"], input=script, check=True, text=True, timeout=15)


def test_non_contiguous_pending_push_is_folded_not_dropped() -> None:
    """A queued push must never be discarded: the server already advanced past it.

    The renderer is serialized, so pushes emitted while it is busy wait in
    `_pendingPush`. Replacing that batch (instead of merging it) loses any row
    whose last content change only travelled in the replaced push — the answer
    stays truncated in the pane until a reload.
    """
    if not shutil.which("node"):
        pytest.skip("Node.js is required for the pending-push regression.")
    source = (
        PROJECT_ROOT / "webui" / "components" / "sync" / "sync-store.js"
    ).read_text(encoding="utf-8")
    source = re.sub(r"^import .*\n", "", source, flags=re.M)
    source = source.replace("export { store, SYNC_MODES };", "")
    message_window = (PROJECT_ROOT / "webui/js/message-window.js").read_text()
    script = """
const { default: assert } = await import('node:assert/strict');
const handlers = new Map();
const socket = {
  addHandlers() {}, onConnect() {}, onDisconnect() {},
  on(name, handler) { handlers.set(name, handler); },
  isConnected: () => true,
  request: async () => ({results: [{ok: true, data: {runtime_epoch: 'epoch', seq_base: 1}}]}),
};
const getNamespacedClient = () => socket;
const createStore = (_name, model) => model;
const invalidateCsrfToken = () => {};
const chatTopStore = {};
const notificationStore = { toastStack: [], lastNotificationVersion: 0, updateFromPoll() {} };
const buildStateRequestPayload = () => ({});
const resetMessageSyncState = () => {};
let cursorResets = 0;
const resetLogCursor = () => { cursorResets += 1; };
const Extensions = {};
const applySnapshot = async () => ({ updated: true });
"""
    script += "\nconst { getMessageCacheKey } = await import('data:text/javascript,' + encodeURIComponent(" + json.dumps(message_window) + "));\n"
    script += source
    script += """
const row = (no, content) => ({ no, id: 'r' + no, type: 'response', content });
const snapshot = (seq, logs, overrides = {}) => ({
  context: 'chat', log_guid: 'log', log_version: seq,
  logs, contexts: null, tasks: null, notifications: [], notifications_guid: 'notifications',
  ...overrides,
});
const envelope = (seq, logs, overrides = {}) => ({
  data: { seq, runtime_epoch: 'epoch', snapshot: snapshot(seq, logs, overrides) },
});

// A queued batch folds the next push instead of being replaced.
const pending = { ...envelope(4, [row(1, 'short answer')]), firstSeq: 4 };
const folded = store._mergePendingPush(pending, envelope(9, [row(2, 'tool'), row(1, 'short answer, final words')]));
assert.equal(folded, true, 'same log pushes must fold');
assert.deepEqual(
  pending.data.snapshot.logs.map((log) => [log.no, log.content]),
  [[1, 'short answer, final words'], [2, 'tool']],
  'newest content wins and untouched rows survive',
);
assert.equal(pending.data.seq, 9, 'the newest sequence drives the gap check');
assert.equal(pending.firstSeq, 4, 'the earliest unrendered sequence is kept');

// A full snapshot supersedes the folded rows.
const full = { ...envelope(11, [row(0, 'greeting')]), firstSeq: 10 };
assert.equal(store._mergePendingPush(full, envelope(12, [row(0, 'greeting'), row(1, 'answer')])), true);
assert.deepEqual(full.data.snapshot.logs.map((log) => log.content), ['greeting', 'answer']);

// A late/replayed push must never move rows backwards.
assert.equal(store._mergePendingPush(pending, envelope(3, [row(1, 'older content')])), false);

// Different chat or log must not be mixed: caller queues it separately.
assert.equal(store._mergePendingPush(pending, envelope(13, [row(1, 'x')], { context: 'other' })), false);
assert.equal(store._mergePendingPush(pending, envelope(14, [row(1, 'x')], { log_guid: 'other-log' })), false);
assert.equal(store._mergePendingPush(null, envelope(15, [row(1, 'x')])), false);
"""
    subprocess.run(["node", "--input-type=module"], input=script, check=True, text=True, timeout=20)


def test_finished_answer_shorter_than_the_server_copy_is_repaired_once() -> None:
    """At turn end the pane must match the server's answer, or repair itself.

    A turn's last content write can be consumed by the client without reaching
    the DOM. The user's only recourse was a reload; the sequencer now compares the
    painted row with the server copy once and forces one full resync.
    """
    if not shutil.which("node"):
        pytest.skip("Node.js is required for the answer-settle regression.")
    source = (
        PROJECT_ROOT / "webui" / "components" / "sync" / "sync-store.js"
    ).read_text(encoding="utf-8")
    source = re.sub(r"^import .*\n", "", source, flags=re.M)
    source = source.replace("export { store, SYNC_MODES };", "")
    message_window = (PROJECT_ROOT / "webui/js/message-window.js").read_text()
    script = """
const { default: assert } = await import('node:assert/strict');
const handlers = new Map();
const socket = {
  addHandlers() {}, onConnect() {}, onDisconnect() {},
  on(name, handler) { handlers.set(name, handler); },
  isConnected: () => true,
  request: async () => ({results: [{ok: true, data: {runtime_epoch: 'epoch', seq_base: 100}}]}),
};
const getNamespacedClient = () => socket;
const createStore = (_name, model) => model;
const invalidateCsrfToken = () => {};
const chatTopStore = {};
const notificationStore = { toastStack: [], lastNotificationVersion: 0, updateFromPoll() {} };
const buildStateRequestPayload = () => ({});
let resets = 0;
const resetMessageSyncState = () => {};
let cursorResets = 0;
const resetLogCursor = () => { cursorResets += 1; };
const Extensions = {};
const applySnapshot = async () => ({ updated: true });
"""
    script += "\nconst { getMessageCacheKey } = await import('data:text/javascript,' + encodeURIComponent(" + json.dumps(message_window) + "));\n"
    script += source
    script += """
const painted = { text: 'short answer' };
globalThis.document = {
  visibilityState: 'visible',
  querySelectorAll: () => [{
    dataset: { messageKey: 'id:x:type:response' },
    querySelector: () => ({ textContent: painted.text }),
  }],
};
globalThis.document.querySelector = () => ({
  dataset: { messageKey: 'id:x:type:response' },
  querySelector: () => ({ textContent: painted.text }),
});
let serverText = 'short answer, and the rest of the answer the pane never painted';
globalThis.sendJsonData = async () => ({ logs: [{ type: 'response', content: serverText }] });
let repaired = 0;
store.sendStateRequest = async (options) => {
  assert.equal(options.forceFull, true, 'the repair must ask for a full snapshot');
  repaired += 1;
};
let polled = 0;
globalThis.poll = async () => { polled += 1; return { ok: true }; };
globalThis.requestAnimationFrame = (fn) => setTimeout(fn, 0);

await store._settleFinalAnswer();
assert.equal(repaired, 1, 'a truncated answer must be repaired with a forced snapshot');
assert.equal(cursorResets, 1, 'the repair drops the stale cursor, not the painted rows');

painted.text = serverText;
repaired = 0; polled = 0; resets = 0; cursorResets = 0; store._settledKey = '';
await store._settleFinalAnswer();
assert.equal(repaired, 0, 'a complete answer must not trigger work');
assert.equal(resets, 0);

// Markdown rendering legitimately shortens the text: same ending means complete.
painted.text = 'short answer, and the rest of the answer the pane never painted'.replace(', and', ' and');
repaired = 0; polled = 0; resets = 0; cursorResets = 0; store._settledKey = '';
await store._settleFinalAnswer();
assert.equal(repaired, 0, 'a shorter but complete-looking row is markdown, not truncation');

// A materially missing tail is truncation and must be repaired.
painted.text = serverText.slice(0, -60);
repaired = 0; polled = 0; resets = 0; cursorResets = 0; store._settledKey = '';
await store._settleFinalAnswer();
assert.equal(repaired, 1, 'a missing answer ending must be repaired');

// A few characters of difference is markdown formatting, not a lost answer.
painted.text = serverText.slice(0, -12);
repaired = 0; polled = 0; resets = 0; cursorResets = 0; store._settledKey = '';
await store._settleFinalAnswer();
assert.equal(repaired, 0, 'a small tail difference must not trigger a full resync');
"""
    subprocess.run(["node", "--input-type=module"], input=script, check=True, text=True, timeout=20)


def test_settle_runs_only_on_the_turn_end_transition() -> None:
    """Progress-inactive pushes are not turn ends; settling on each one re-renders.

    Every sidebar/notification push from any chat reports `log_progress_active:
    false`. Scheduling the settle on all of them made it run about once per
    second, each with an HTTP poll and — on a tail mismatch — a full render-state
    reset, which the user sees as the chat page reloading over and over.
    """
    if not shutil.which("node"):
        pytest.skip("Node.js is required for the settle-gating regression.")
    source = (
        PROJECT_ROOT / "webui" / "components" / "sync" / "sync-store.js"
    ).read_text(encoding="utf-8")
    source = re.sub(r"^import .*\n", "", source, flags=re.M)
    source = source.replace("export { store, SYNC_MODES };", "")
    message_window = (PROJECT_ROOT / "webui/js/message-window.js").read_text()
    script = """
const { default: assert } = await import('node:assert/strict');
const handlers = new Map();
const socket = {
  addHandlers() {}, onConnect() {}, onDisconnect() {},
  on(name, handler) { handlers.set(name, handler); },
  isConnected: () => true,
  request: async () => ({results: [{ok: true, data: {runtime_epoch: 'epoch', seq_base: 1}}]}),
};
const getNamespacedClient = () => socket;
const createStore = (_name, model) => model;
const invalidateCsrfToken = () => {};
const chatTopStore = {};
const notificationStore = { toastStack: [], lastNotificationVersion: 0, updateFromPoll() {} };
const buildStateRequestPayload = () => ({});
const resetMessageSyncState = () => {};
let cursorResets = 0;
const resetLogCursor = () => { cursorResets += 1; };
const Extensions = {};
const applySnapshot = async () => ({ updated: true });
"""
    script += "\nconst { getMessageCacheKey } = await import('data:text/javascript,' + encodeURIComponent(" + json.dumps(message_window) + "));\n"
    script += source
    script += """
await store.init();
const push = handlers.get('state_push');
const envelope = (seq, progress) => ({data: {seq, runtime_epoch: 'epoch', snapshot: {
  context: 'chat', log_guid: 'log', log_version: seq,
  logs: [{no: 1, id: 'r1', type: 'response', content: 'answer'}],
  contexts: null, tasks: null, notifications: [], notifications_guid: 'notifications',
  log_progress_active: progress,
}}});
let scheduled = 0;
store._scheduleSettleFinalAnswer = () => { scheduled += 1; };

// Two idle pushes (notifications, sidebar of another chat) must not schedule.
push(envelope(2, false));
await store._pushQueue;
push(envelope(3, false));
await store._pushQueue;
assert.equal(scheduled, 0, 'progress-inactive pushes alone must not settle');

// A real turn end (true -> false) schedules exactly once.
push(envelope(4, true));
await store._pushQueue;
push(envelope(5, false));
await store._pushQueue;
assert.equal(scheduled, 1, 'the turn-end transition schedules one settle');

// A second idle push right after must not add another.
push(envelope(6, false));
await store._pushQueue;
assert.equal(scheduled, 1, 'later idle pushes must not re-settle');
"""
    subprocess.run(["node", "--input-type=module"], input=script, check=True, text=True, timeout=20)


def test_recovery_keeps_the_painted_rows() -> None:
    """Resync must not clear the render window: that blanked the pane for seconds.

    `resetMessageSyncState()` drops the painted rows as well as the cursor, so
    every heal/settle blanked the chat until the next snapshot arrived — the
    "page reloads periodically" report. Recovery paths drop only the cursor.
    """
    if not shutil.which("node"):
        pytest.skip("Node.js is required for the recovery regression.")
    source = (
        PROJECT_ROOT / "webui" / "components" / "sync" / "sync-store.js"
    ).read_text(encoding="utf-8")
    source = re.sub(r"^import .*\n", "", source, flags=re.M)
    source = source.replace("export { store, SYNC_MODES };", "")
    message_window = (PROJECT_ROOT / "webui/js/message-window.js").read_text()
    script = """
const { default: assert } = await import('node:assert/strict');
const handlers = new Map();
const socket = {
  addHandlers() {}, onConnect() {}, onDisconnect() {},
  on(name, handler) { handlers.set(name, handler); },
  isConnected: () => true,
  request: async () => ({results: [{ok: true, data: {runtime_epoch: 'epoch', seq_base: 1}}]}),
};
const getNamespacedClient = () => socket;
const createStore = (_name, model) => model;
const invalidateCsrfToken = () => {};
const chatTopStore = {};
const notificationStore = { toastStack: [], lastNotificationVersion: 0, updateFromPoll() {} };
const buildStateRequestPayload = () => ({});
let windowClears = 0;
const resetMessageSyncState = () => { windowClears += 1; };
let cursorDrops = 0;
const resetLogCursor = () => { cursorDrops += 1; };
const Extensions = {};
const applySnapshot = async (snapshot) =>
  snapshot.context === 'other' ? { updated: false, skipped: true } : { updated: true };
"""
    script += "\nconst { getMessageCacheKey } = await import('data:text/javascript,' + encodeURIComponent(" + json.dumps(message_window) + "));\n"
    script += source
    script += """
await store.init();
const push = handlers.get('state_push');
store.sendStateRequest = async () => {};
const envelope = (seq, context = 'chat') => ({data: {seq, runtime_epoch: 'epoch', snapshot: {
  context, log_guid: 'log', log_version: seq,
  logs: [{no: 1, id: 'r1', type: 'response', content: 'answer'}],
  contexts: null, tasks: null, notifications: [], notifications_guid: 'notifications',
  log_progress_active: false,
}}});

// A skipped snapshot triggers the heal path.
push(envelope(2, 'other'));
await store._pushQueue;
assert.equal(cursorDrops, 1, 'recovery drops the cursor');
assert.equal(windowClears, 0, 'recovery must not clear the painted rows');

// A seq gap takes the same path.
push(envelope(9));
await store._pushQueue;
assert.equal(windowClears, 0, 'a seq-gap resync must not blank the pane either');
assert.ok(cursorDrops >= 2);
"""
    subprocess.run(["node", "--input-type=module"], input=script, check=True, text=True, timeout=20)

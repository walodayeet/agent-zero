import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = path => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8');
const withoutImports = text => text.replace(/^import[\s\S]*?;\n/gm, '').replace(/^export /gm, '');
const section = (text, start, end) => text.slice(text.indexOf(start), text.indexOf(end)).replace(/^export /gm, '');

test('older page rejects stale context, reset epoch and GUID without merging', async () => {
  let resolveRequest;
  const merged = [], availability = [];
  const sandbox = vm.createContext({
    context: 'a', lastLogGuid: 'guid-a', lastLogStart: 100, messageSyncEpoch: 1, olderLogRecovery: null,
    OLDER_LOGS_CANCELLED: Symbol('cancelled'), olderLogCancels: new Set(),
    getUserTimezone: () => 'UTC', console, setTimeout() {},
    sendJsonData: () => new Promise(resolve => { resolveRequest = resolve; }),
    msgs: { mergeOlderMessages: async rows => merged.push(...rows), setOlderLogAvailability: value => availability.push(value) },
  });
  vm.runInContext(section(source('webui/index.js'), 'export async function loadOlderLogs(', '\nmsgs.setOlderLogLoader('), sandbox);
  for (const mutate of [
    () => { sandbox.context = 'b'; },
    () => { sandbox.messageSyncEpoch++; },
    () => { sandbox.lastLogGuid = 'guid-b'; },
  ]) {
    sandbox.context = 'a'; sandbox.lastLogGuid = 'guid-a'; sandbox.lastLogStart = 100;
    const pending = sandbox.loadOlderLogs(40);
    mutate();
    resolveRequest({ logs: [{ no: 60 }], log_start: 60 });
    assert.equal(await pending, false);
    assert.equal(sandbox.lastLogStart, 100);
    assert.equal(merged.length, 0);
    assert.equal(availability.length, 0);
  }
  const valid = sandbox.loadOlderLogs(40);
  resolveRequest({ logs: [{ no: 60 }], log_start: 60 });
  assert.equal(await valid, true);
  assert.equal(sandbox.lastLogStart, 60);
  assert.equal(merged.length, 1);
});

test('mismatched pages leave cursor intact and schedule one fenced recovery', async () => {
  let resolveRequest;
  const callbacks = [], merged = [], availability = [], polls = [];
  const sandbox = vm.createContext({
    context: 'a', lastLogGuid: 'old', lastLogStart: 100, messageSyncEpoch: 1, olderLogRecovery: null,
    OLDER_LOGS_CANCELLED: Symbol('cancelled'), olderLogCancels: new Set(),
    getUserTimezone: () => 'UTC', console,
    setTimeout: fn => callbacks.push(fn), poll: options => { polls.push(options.forceFull); },
    sendJsonData: () => new Promise(resolve => { resolveRequest = resolve; }),
    msgs: { mergeOlderMessages: async rows => merged.push(...rows), setOlderLogAvailability: value => availability.push(value) },
  });
  vm.runInContext(section(source('webui/index.js'), 'export async function loadOlderLogs(', '\nmsgs.setOlderLogLoader('), sandbox);
  for (const logs of [[{ no: 60 }], []]) {
    const pending = sandbox.loadOlderLogs(40);
    resolveRequest({ log_guid: 'new', logs, log_start: 60 });
    assert.equal(await pending, false);
  }
  assert.equal(sandbox.lastLogStart, 100);
  assert.equal(merged.length, 0);
  assert.equal(availability.length, 0);
  assert.equal(callbacks.length, 1);
  await callbacks.shift()();
  assert.deepEqual(polls, [true]);
  sandbox.messageSyncEpoch++;
  const pending = sandbox.loadOlderLogs(40);
  resolveRequest({ log_guid: 'new', logs: [], log_start: 0 });
  assert.equal(await pending, false);
  sandbox.context = 'b'; sandbox.context = 'a'; sandbox.messageSyncEpoch += 2;
  await callbacks.shift()();
  assert.deepEqual(polls, [true]);
});

test('poll ignores response after context A to B to A', async () => {
  let resolveRequest, applied = 0;
  const sandbox = vm.createContext({
    context: 'a', messageSyncEpoch: 1, lastLogVersion: 0,
    notificationStore: { lastNotificationVersion: 0 }, getUserTimezone: () => 'UTC', console,
    sendJsonData: () => new Promise(resolve => { resolveRequest = resolve; }),
    applySnapshot: async () => { applied++; }, setConnectionStatus() {},
  });
  vm.runInContext(section(source('webui/index.js'), 'export async function poll(', '\nglobalThis.poll = poll;'), sandbox);
  const pending = sandbox.poll();
  sandbox.context = 'b'; sandbox.messageSyncEpoch++;
  sandbox.context = 'a'; sandbox.messageSyncEpoch++;
  resolveRequest({ context: 'a', logs: [] });
  await pending;
  assert.equal(applied, 0);
});

test('recovery poll requests full state', async () => {
  let request;
  const sandbox = vm.createContext({
    context: 'a', messageSyncEpoch: 1, lastLogVersion: 99,
    notificationStore: { lastNotificationVersion: 0 }, getUserTimezone: () => 'UTC', console,
    sendJsonData: async (_url, payload) => { request = payload; return {}; },
    applySnapshot: async () => ({ updated: false }), setConnectionStatus() {},
  });
  vm.runInContext(section(source('webui/index.js'), 'export async function poll(', '\nglobalThis.poll = poll;'), sandbox);
  await sandbox.poll({ forceFull: true });
  assert.equal(request.log_from, 0);
  await sandbox.poll();
  assert.equal(request.log_from, 99);
});

test('empty identity remains compatible for older pages', async () => {
  let resolveRequest;
  const merged = [];
  const sandbox = vm.createContext({
    context: 'a', lastLogGuid: 'old', lastLogStart: 100, messageSyncEpoch: 1, olderLogRecovery: null,
    OLDER_LOGS_CANCELLED: Symbol('cancelled'), olderLogCancels: new Set(),
    getUserTimezone: () => 'UTC', console, setTimeout() {},
    sendJsonData: () => new Promise(resolve => { resolveRequest = resolve; }),
    msgs: { mergeOlderMessages: async rows => merged.push(...rows), setOlderLogAvailability() {} },
  });
  vm.runInContext(section(source('webui/index.js'), 'export async function loadOlderLogs(', '\nmsgs.setOlderLogLoader('), sandbox);
  const pending = sandbox.loadOlderLogs(40);
  resolveRequest({ log_guid: '', logs: [{ no: 60 }], log_start: 60 });
  assert.equal(await pending, true);
  assert.equal(merged.length, 1);
});

test('navigation pages past oversize runs to strictly earlier and later users', async () => {
  const scrolls = [];
  const tops = new Map();
  let userEls = [];
  let state = { hasOlder: true, hasNewer: true, total: 60, start: 0, end: 60 };
  let pendingLoad = null;
  let loads = 0;
  const userEl = (key) => ({
    dataset: { messageKey: key },
    getBoundingClientRect: () => ({ top: tops.get(key) || 0 }),
    scrollIntoView: (options) => scrolls.push({ key, options }),
  });
  const scroller = {
    dataset: { chatContext: 'a', chatSyncEpoch: '1' },
    scrollTop: 0, clientHeight: 600, scrollHeight: 600,
    getBoundingClientRect: () => ({ top: 0 }),
    addEventListener() {},
    querySelectorAll: () => userEls,
    scrollTo() {},
  };
  const sandbox = vm.createContext({
    createStore: (_name, model) => model,
    getMessageWindowState: () => state,
    loadAdjacentMessageWindow: () => {
      loads++;
      return new Promise((resolve) => { pendingLoad = resolve; });
    },
    document: { getElementById: () => scroller },
  });
  const nav = vm.runInContext(
    withoutImports(source('webui/components/chat/navigation/chat-navigation-store.js'))
      .replace(/export \{ store \};/, '') + '\nstore;',
    sandbox,
  );
  const flush = async () => { for (let i = 0; i < 8; i++) await Promise.resolve(); };

  // Previous: the current user is mounted at the top; a user already mounted is
  // NOT enough. Two pages must be requested before a strictly earlier user
  // arrives, and Prev must land on that earlier row, not repeat the current one.
  userEls = [userEl('U1')];
  tops.set('U1', 30);
  let pending = nav.scrollToPrevUserMessage();
  await flush();
  assert.equal(loads, 1, 'first page requested despite a mounted current user');
  state = { ...state, total: 100, start: 0, end: 100 };
  pendingLoad(true);
  await flush();
  assert.equal(loads, 2, 'a page without an earlier user keeps paging');
  userEls = [userEl('U0'), userEl('U1')];
  tops.set('U0', -60);
  tops.set('U1', 30);
  state = { ...state, total: 140, start: 0, end: 140 };
  pendingLoad(true);
  await pending;
  assert.equal(scrolls.length, 1);
  assert.equal(scrolls[0].key, 'U0', 'Prev lands on the strictly earlier user');

  // Next: page newer until a user after the captured origin appears.
  scrolls.length = 0;
  loads = 0;
  pendingLoad = null;
  userEls = [userEl('U1')];
  tops.set('U1', 30);
  state = { hasOlder: true, hasNewer: true, total: 140, start: 0, end: 140 };
  pending = nav.scrollToNextUserMessage();
  await flush();
  assert.equal(loads, 1, 'Next pages past the giant run');
  userEls = [userEl('U1'), userEl('U2')];
  tops.set('U2', 200);
  pendingLoad(true);
  await pending;
  assert.equal(scrolls.length, 1);
  assert.equal(scrolls[0].key, 'U2', 'Next lands on the later user');

  // User wheel intent while a page is loading aborts the stale jump.
  scrolls.length = 0;
  loads = 0;
  pendingLoad = null;
  userEls = [userEl('U1')];
  state = { hasOlder: true, hasNewer: true, total: 140, start: 0, end: 140 };
  pending = nav.scrollToPrevUserMessage();
  await flush();
  nav._userIntentAt = Date.now() + 1;
  userEls = [userEl('U0'), userEl('U1')];
  pendingLoad(true);
  await pending;
  assert.equal(scrolls.length, 0, 'user intent cancels the pending jump');

  // A->B->A: the sync epoch changed under the request; never merge/scroll.
  nav._userIntentAt = 0;
  loads = 0;
  pendingLoad = null;
  userEls = [userEl('U1')];
  pending = nav.scrollToPrevUserMessage();
  await flush();
  scroller.dataset.chatSyncEpoch = '2';
  userEls = [userEl('U0'), userEl('U1')];
  pendingLoad(true);
  await pending;
  assert.equal(scrolls.length, 0, 'a new chat epoch aborts the stale navigation');
});

test('edge rebuild preserves reader intent and permits next tail request', async () => {
  let release, scrolls = 0;
  const history = { scrollHeight: 500, set scrollTop(value) { scrolls++; }, scrollTo() { scrolls++; } };
  const window = { start: 0, end: 40, hasOlder: true,
    isAtTail() { return this.end === 100; },
    showTail() { this.start = 40; this.end = 100; },
    showHead() { this.start = 0; this.end = 60; },
  };
  const sandbox = vm.createContext({
    _messageRenderGeneration: 1, _messageWindowIntentEpoch: 0, _messageRenderQueue: Promise.resolve(),
    _messageWindow: window, _messageWindowPinnedUp: false, _messageWindowFollowTail: true,
    getChatHistoryEl: () => history, cancelPendingScroll() {},
    initialTailCount: () => 20, scheduleTailFill() {},
    renderMessageWindow: () => new Promise(resolve => { release = resolve; }),
  });
  vm.runInContext(section(source('webui/js/messages.js'), 'export function scrollMessageWindowToEdge(', '\nexport function getMessageWindowState('), sandbox);
  const pending = sandbox.scrollMessageWindowToEdge('end');
  await Promise.resolve();
  sandbox._messageWindowIntentEpoch++;
  release(null);
  assert.equal(await pending, false);
  assert.deepEqual([window.start, window.end, scrolls], [0, 40, 0]);
  assert.equal(sandbox._messageWindowFollowTail, false);
  const retry = sandbox.scrollMessageWindowToEdge('end');
  await Promise.resolve();
  release({});
  assert.equal(await retry, true);
  assert.deepEqual([window.start, window.end, scrolls], [40, 100, 1]);
});

test('detail from live history waits for staging and stale details do not render', async () => {
  const live = { isConnected: true }, staged = { isConnected: true };
  const calls = [];
  let release;
  const sandbox = vm.createContext({
    _chatHistory: { classList: { contains: () => true }, contains: step => step === staged },
    _messageWindowRenderPromise: Promise.resolve(), _messageRenderGeneration: 1,
    _messageRenderQueue: new Promise(resolve => { release = resolve; }),
    renderDeferredMessageDetail: async message => calls.push(message),
  });
  vm.runInContext(section(source('webui/js/messages.js'), 'function requestDeferredMessageDetail(', '\nfunction bindMessageWindow('), sandbox);
  await sandbox.requestDeferredMessageDetail('stage', staged);
  const pending = sandbox.requestDeferredMessageDetail('live', live);
  assert.deepEqual(calls, ['stage']);
  sandbox._messageRenderGeneration++;
  release();
  await pending;
  assert.deepEqual(calls, ['stage']);
});

function gateHarness() {
  const saved = new Map();
  const sandbox = vm.createContext({
    document: { addEventListener() {} },
    sessionStorage: { getItem: key => saved.get(key), setItem: (key, value) => saved.set(key, value), removeItem: key => saved.delete(key) },
    createStore: (_name, model) => model,
    modelConfigStore: {}, onboardingStore: {},
  });
  const gate = vm.runInContext(withoutImports(source('webui/components/chat/model-gate-store.js')) + '\nstore;', sandbox);
  gate.start({ message: 'Old prompt', messageId: 'old', attachments: [], context: 'chat-a' });
  return { gate, saved, sandbox };
}

test('clear discards pending setup recovery and prevents a late readiness check from resending', async () => {
  const { gate, saved, sandbox } = gateHarness();
  let ready;
  gate.canSendToModel = () => new Promise(resolve => { ready = resolve; });
  sandbox.sendMessage = async () => assert.fail('cleared prompt was dispatched');
  const dispatch = gate.dispatchPendingIfConfigured();
  gate.resetContext('other-chat');
  assert.equal(saved.size, 1, 'resetting another chat discarded this pending prompt');
  gate.resetContext('chat-a');
  ready(true);
  await dispatch;
  assert.equal(gate.pending, null);
  assert.equal(gate.active, false);
  assert.equal(gate.connected, false);
  assert.equal(gate.gateMessageId, '');
  assert.equal(saved.size, 0);
  assert.equal(gate.syntheticMessages('chat-a').length, 0);

  gate.start({ message: 'Next', messageId: 'next', attachments: [], context: 'chat-a' });
  gate.pending = null;
  gate.connected = true;
  gate.resetContext('chat-a');
  assert.equal(gate.connected, false, 'old model-connected chip survived reset');
});

test('chat reset clears its gate only after the backend accepts the reset', async () => {
  const { gate } = gateHarness();
  const calls = [];
  const sandbox = vm.createContext({
    createStore: (_name, model) => model,
    getContext: () => 'chat-a', modelGateStore: gate,
    sendJsonData: async (...args) => { calls.push(args); throw Error('offline'); },
    toastFetchError() {},
  });
  const text = source('webui/components/sidebar/chats/chats-store.js');
  const chats = vm.runInContext(withoutImports(text.slice(0, text.indexOf('export { store };'))) + '\nstore;', sandbox);
  await chats.resetChat();
  assert.ok(gate.pending, 'failed reset lost the pending prompt');
  sandbox.sendJsonData = async (...args) => { calls.push(args); };
  await chats.resetChat();
  assert.equal(calls[1][0], '/chat_reset');
  assert.equal(calls[1][1].context, 'chat-a');
  assert.equal(gate.pending, null);
});

test('a changed log GUID drops cached history and setup state before replaying the new chat', async () => {
  const { gate } = gateHarness();
  const windowModule = await import('data:text/javascript;base64,' + Buffer.from(source('webui/js/message-window.js')).toString('base64'));
  const cache = new windowModule.MessageWindow();
  cache.merge([{ no: 0, id: 'old-history', type: 'user' }, ...gate.syntheticMessages('chat-a')]);
  let cleared = 0, resynced = 0;
  const history = { dataset: {}, replaceChildren() { cleared++; } };
  const sandbox = vm.createContext({
    context: 'chat-a', lastLogGuid: 'old-guid', lastLogVersion: 12, lastSpokenNo: 11,
    messageSyncEpoch: 0, logStartInitialized: true,
    modelGateStore: gate, callJsExtensions: async () => {},
    setActiveTurnSummary() {}, clearActiveTurnSummary() {}, syncChatHistoryIdentity() {},
    document: { getElementById: () => history }, cancelPendingScroll() {},
    _messageRenderGeneration: 0, _renderCache: new Map(), _messageWindow: cache, _massRender: false, _windowedRender: false,
    _scrollOnNextProcessGroup: null, _messageWindowFollowTail: false, _messageWindowLoadingDirection: null,
    _messageWindowSuppressScrollEvents: false, _messageWindowPointerActive: false, _messageWindowUserScrollUntil: 0,
    _messageWindowResizeObserver: null, _processGroupStepLimits: new Map(), _replayHiddenSteps: new Set(), _renderedProcessGroupPages: new Map(),
    chatsStore: { contexts: [] }, tasksStore: { tasks: [] },
    setMessages: async logs => {
      assert.equal(history.dataset.turnActive, '1', 'live flag must precede row rendering');
      cache.merge(logs);
    }, afterMessagesUpdate() {}, updateProgress() {},
    notificationStore: { updateFromPoll() {} }, inputStore: { applyPausedSnapshot() {} },
    messageQueueStore: { updateFromPoll() {} },
    finishChatLoading() {},
  });
  // This test owns the index.js generation/cursor reset, not the renderer's
  // internal reset implementation (messages.js is the renderer owner's file).
  sandbox.resetMessageRenderState = () => {
    cache.reset([]);
    history.replaceChildren();
  };
  sandbox.msgs = { resetMessageRenderState: sandbox.resetMessageRenderState, setOlderLogAvailability() {} };
  vm.runInContext(section(source('webui/index.js'), 'export async function applySnapshot(', 'export async function poll('), sandbox);
  await sandbox.applySnapshot({ context: 'chat-a', log_guid: 'new-guid', log_version: 0, logs: [] }, {
    onLogGuidReset: async () => { resynced++; },
  });
  assert.equal(cache.size, 0);
  assert.equal(cleared, 1);
  assert.equal(gate.pending, null);
  assert.equal(sandbox.lastLogVersion, 0);
  assert.equal(sandbox.lastSpokenNo, 0);
  assert.equal(resynced, 1);
  await sandbox.applySnapshot({ context: 'chat-a', log_guid: 'new-guid', log_version: 3, turn_active: true, logs: [
    { no: 0, id: 'new-user', type: 'user' },
    { no: 1, id: 'new-turn', type: 'agent' },
    { no: 2, id: 'new-turn', type: 'response' },
  ] });
  assert.equal(cache.size, 3);
  assert.ok(cache.visibleMessages().every(log => log.id.startsWith('new-')));
  assert.equal(sandbox.lastLogStart, 0);
  await sandbox.applySnapshot({ context: 'chat-a', log_guid: 'new-guid', log_version: 4, log_start: 2, turn_active: true, logs: [
    { no: 2, id: 'new-turn', type: 'response' },
  ] });
  assert.equal(sandbox.lastLogStart, 0, 'sparse updates must not advance the oldest loaded cursor');
});

test('staging detail cleanup skips viewport geometry while live history preserves it', () => {
  let staging = true, reads = 0;
  const history = { contains: () => true, classList: { contains: () => staging },
    getBoundingClientRect() { reads++; return { top: 100 }; } };
  const step = { getBoundingClientRect() { reads++; return { bottom: 90 }; } };
  const sandbox = vm.createContext({ getChatHistoryEl: () => history });
  vm.runInContext(section(source('webui/js/messages.js'), 'function stepIsAboveViewport(', 'function discardProcessStepDetail('), sandbox);
  assert.equal(sandbox.stepIsAboveViewport(step), false);
  assert.equal(reads, 0, 'offscreen staging must not force layout');
  staging = false;
  assert.equal(sandbox.stepIsAboveViewport(step), true, 'live above-viewport guard remains');
  assert.equal(reads, 2);
});

test('answer-only final group participates in summary refresh', () => {
  const answer = { type: 'response' };
  const group = { key: 'final', turnFinal: true, turnSteps: 2, turnStart: 1, turnEnd: 5 };
  const sandbox = vm.createContext({
    _messageProcessGroups: new WeakMap([[answer, group]]),
    _messageIsProcessStep: new WeakSet(),
  });
  vm.runInContext(section(source('webui/js/messages.js'), 'function getProcessGroupPageState(', '\nfunction getProcessGroupRenderMessages('), sandbox);
  const state = sandbox.getProcessGroupPageState([answer]).get('final');
  assert.equal(state.group.turnSteps, 2);
  assert.equal(state.steps.length, 0);
});

test('classifier keeps every root response standalone and finalizes only the real final', async () => {
  const windowModule = await import('data:text/javascript;base64,' +
    Buffer.from(source('webui/js/message-window.js')).toString('base64'));
  const messages = [
    { no: 0, id: 'u', type: 'user', timestamp: 100 },
    { no: 1, id: 'g1', type: 'agent', timestamp: 101 },
    { no: 2, id: 'r1', type: 'response', agentno: 0, timestamp: 102, kvps: { finished: true } },
    { no: 3, id: 'g2', type: 'agent', timestamp: 103 },
    { no: 4, id: 'r2', type: 'response', agentno: 0, timestamp: 104,
      kvps: { response_completed_at: 120 } },
    { no: 5, id: 'post', type: 'info', timestamp: 130, content: 'cleanup' },
    { no: 6, id: 'late-tool', type: 'tool', timestamp: 131 },
    { no: 7, id: 'late-warning', type: 'warning', timestamp: 132 },
  ];
  const units = windowModule.classifyMessageRenderUnits(messages);
  assert.ok(units[1].group, 'generation row opens a run');
  assert.equal(units[2].group, null, 'commentary response is standalone');
  assert.notEqual(units[3].group, units[1].group, 'a response cuts the run');
  assert.equal(units[4].group, null, 'final response is standalone');
  assert.equal(units[5].group, null, 'post-final artifacts open no run');
  assert.equal(units[5].afterFinal, true);
  assert.equal(units[5].postFinal, undefined, 'no generic hide tag is fabricated');
  assert.equal(units[6].group, null, 'a delayed tool result opens no run');
  assert.equal(units[6].afterFinal, true);
  assert.equal(units[6].postFinal, undefined, 'substantive rows stay renderable');
  assert.equal(units[7].group, null, 'a delayed warning opens no run');
  assert.equal(units[7].afterFinal, true);
  assert.notEqual(units[2].key, units[4].key, 'each root response has its own row key');
  const turn = units[0].turn;
  assert.equal(turn.key, 'id:u:type:user');
  assert.equal(turn.userNo, 0);
  assert.equal(turn.current, true);
  assert.equal(turn.start, 100);
  assert.equal(turn.end, 120, 'completion time, not the next user or a stale response timestamp');
  assert.equal(turn.steps, 1, 'max(toolSteps, agentRows-1, 0)');
  assert.equal(turn.state, 'completed');
  assert.equal(turn.completed, true);
  assert.equal(turn.stopped, false);
  assert.equal(turn.final, true);
  assert.equal(turn.partial, false);
  assert.equal(turn.stepsExact, true);
  assert.equal(turn.warningSteps, 0, 'post-final warnings do not inflate the turn');
  assert.equal(turn.infoSteps, 0, 'post-final bookkeeping does not inflate the turn');
  for (const unit of units) assert.equal(unit.turn, turn, 'metadata is shared by the whole turn');
});

test('legacy finished-only answers stay honestly ended without the final marker', async () => {
  const windowModule = await import('data:text/javascript;base64,' +
    Buffer.from(source('webui/js/message-window.js')).toString('base64'));
  const units = windowModule.classifyMessageRenderUnits([
    { no: 0, id: 'u', type: 'user', timestamp: 100 },
    { no: 1, id: 'g', type: 'agent', timestamp: 101 },
    { no: 2, id: 'r', type: 'response', agentno: 0, timestamp: 102,
      kvps: { finished: true } },
    { no: 3, id: 'next-user', type: 'user', timestamp: 200 },
  ]);
  assert.equal(units[0].turn.state, 'ended');
  assert.equal(units[0].turn.completed, false);
  assert.equal(units[0].turn.final, false);
  assert.equal(units[0].turn.end, 102, 'the honest last-row timestamp');
});

test('server turn summary max-merges a partial cache and survives row updates', async () => {
  const windowModule = await import('data:text/javascript;base64,' +
    Buffer.from(source('webui/js/message-window.js')).toString('base64'));
  const summary = {
    key: 'no:0', user_no: 0, steps: 207, start: 50, end: 900,
    state: 'stopped', version: 12,
  };
  const partial = [
    ...Array.from({ length: 4 }, (_, index) => ({
      no: 100 + index, id: `s${index}`, type: 'tool', timestamp: 100 + index,
    })),
  ];
  partial[partial.length - 1].turn_summary = summary;
  const units = windowModule.classifyMessageRenderUnits(partial);
  assert.equal(units[0].turn.key, 'no:0');
  assert.equal(units[0].turn.userNo, 0);
  assert.equal(units[0].turn.steps, 207, 'whole-turn count beats the partial cache');
  assert.equal(units[0].turn.end, 900);
  assert.equal(units[0].turn.state, 'stopped');
  assert.equal(units[0].turn.stopped, true);
  assert.equal(units[0].turn.final, false);
  assert.equal(units[0].turn.partial, true);
  assert.equal(units[0].turn.stepsExact, true, 'the server summary is authoritative');

  const win = new windowModule.MessageWindow({ initialLimit: 60, pageSize: 60, maxWindow: 120 });
  win.merge([{ no: 1, id: 'tool-1', type: 'tool', turn_summary: summary }]);
  win.merge([{ no: 0, id: 'user-0', type: 'user', timestamp: 50 }]);
  let user = win._records.map((record) => record.message)
    .find((message) => message.type === 'user');
  assert.equal(user.kvps.turn_summary.steps, 207, 'pending summary lands on the real user row');
  win.merge([{ no: 1, id: 'tool-1', type: 'tool' }]);
  win.merge([{ no: 1, id: 'tool-1', type: 'tool',
    turn_summary: { ...summary, steps: 208, version: 13 } }]);
  user = win._records.map((record) => record.message)
    .find((message) => message.type === 'user');
  assert.equal(user.kvps.turn_summary.steps, 208, 'tool-only delta refreshes the cached user row');
  win.merge([{ no: 1, id: 'tool-1', type: 'tool' }]);
  user = win._records.map((record) => record.message)
    .find((message) => message.type === 'user');
  assert.equal(user.kvps.turn_summary.steps, 208, 'a summary-less update keeps the marker');
});

test('window bounds cap oversize runs and paging always progresses', async () => {
  const windowModule = await import('data:text/javascript;base64,' +
    Buffer.from(source('webui/js/message-window.js')).toString('base64'));
  const logs = Array.from({ length: 300 }, (_, no) => ({
    no, id: `s${no}`, type: 'tool', timestamp: no,
  }));
  const win = new windowModule.MessageWindow({
    initialLimit: 60, pageSize: 60, maxWindow: 120,
    getUnitKeys: () => logs.map(() => 'one-oversize-run'),
  });
  win.reset(logs);
  assert.equal(win.visibleEnd, 300, 'tail window keeps the newest record');
  assert.ok(win.renderedCount <= 120, 'oversize run never expands beyond maxWindow');
  let previousStart = win.visibleStart;
  let steps = 0;
  while (win.hasOlder && steps < 10) {
    win.shiftOlder();
    steps++;
    assert.ok(win.renderedCount <= 120);
    assert.ok(win.visibleStart < previousStart, 'older paging strictly progresses');
    previousStart = win.visibleStart;
  }
  assert.equal(win.visibleStart, 0);
  previousStart = win.visibleStart;
  while (win.hasNewer && steps < 20) {
    win.shiftNewer();
    steps++;
    assert.ok(win.renderedCount <= 120);
    assert.ok(win.visibleStart > previousStart || win.visibleEnd > 0);
    previousStart = win.visibleStart;
  }
  assert.equal(win.visibleEnd, 300);

  const mixed = Array.from({ length: 300 }, (_, no) => ({
    no, id: `m${no}`, type: 'tool', timestamp: no,
  }));
  const aligned = new windowModule.MessageWindow({
    initialLimit: 60, pageSize: 60, maxWindow: 120,
    getUnitKeys: (messages) => messages.map((message) =>
      message.no >= 135 && message.no < 195 ? 'small-group' : `entry-${message.no}`),
  });
  aligned.reset(mixed);
  aligned.start = 180;
  aligned.end = 280;
  assert.equal(aligned.visibleStart, 135, 'a fitting starting group stays whole');
  assert.ok(aligned.renderedCount <= 120);
});

test('disjoint runs sharing a first-row id keep distinct groups', async () => {
  const windowModule = await import('data:text/javascript;base64,' +
    Buffer.from(source('webui/js/message-window.js')).toString('base64'));
  const units = windowModule.classifyMessageRenderUnits([
    { no: 1, id: 'same', type: 'agent', timestamp: 1 },
    { no: 2, id: 'answer-1', type: 'response', agentno: 0, timestamp: 2 },
    { no: 3, id: 'same', type: 'agent', timestamp: 3 },
    { no: 4, id: 'answer-2', type: 'response', agentno: 0, timestamp: 4 },
  ]);
  assert.ok(units[0].group);
  assert.ok(units[2].group);
  assert.notEqual(units[0].group, units[2].group, 'a raw id must not reuse a run');
  assert.notEqual(units[0].group.key, units[2].group.key);
  assert.equal(units[0].key, units[0].group.key);
  assert.equal(units[2].key, units[2].group.key);
});

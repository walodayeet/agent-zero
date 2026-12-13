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

test('navigation does not scroll after cancelled page load', async () => {
  let resolveLoad, scrolls = 0;
  const scroller = { getBoundingClientRect: () => ({ top: 0 }) };
  const sandbox = vm.createContext({
    createStore: (_name, model) => model,
    getMessageWindowState: () => ({ hasOlder: true, hasNewer: true }),
    loadAdjacentMessageWindow: () => new Promise(resolve => { resolveLoad = resolve; }),
    document: { getElementById: () => scroller },
  });
  const nav = vm.runInContext(withoutImports(source('webui/components/chat/navigation/chat-navigation-store.js')).replace(/export \{ store \};/, '') + '\nstore;', sandbox);
  nav._getUserMessagePositions = () => [];
  nav._scrollToLastUserAboveThreshold = () => scrolls++;
  nav._scrollToFirstUserBelowThreshold = () => scrolls++;
  for (const method of ['scrollToPrevUserMessage', 'scrollToNextUserMessage']) {
    const before = scrolls;
    const pending = nav[method]();
    resolveLoad(false);
    await pending;
    assert.equal(scrolls, before);
    const success = nav[method]();
    resolveLoad(true);
    await success;
    assert.equal(scrolls, before + 1);
  }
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

test('stale paging cannot shift new chat or clear its loading indicator', async () => {
  let release;
  let shifts = 0;
  const sandbox = vm.createContext({
    _messageRenderGeneration: 1, _messageWindowLoadingDirection: null,
    _messageRenderQueue: Promise.resolve(),
    _messageWindow: { shiftOlder() { shifts++; return false; } },
    _olderLogLoader: () => new Promise(resolve => { release = resolve; }),
    getChatHistoryEl: () => ({}), setMessageWindowIndicatorLoading() {},
    renderMessageWindow: async () => {},
  });
  vm.runInContext(section(source('webui/js/messages.js'), 'export function loadAdjacentMessageWindow(', '\nexport function scrollMessageWindowToEdge('), sandbox);
  const pending = sandbox.loadAdjacentMessageWindow('older');
  await Promise.resolve();
  sandbox._messageRenderGeneration++;
  sandbox._messageWindowLoadingDirection = 'older';
  release(true);
  assert.equal(await pending, false);
  assert.equal(shifts, 1);
  assert.equal(sandbox._messageWindowLoadingDirection, 'older');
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
  vm.runInContext(section(source('webui/js/messages.js'), 'export function resetMessageRenderState(', '\nfunction normalizeMessages('), sandbox);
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

test('reasoning belongs only to current live turn', async () => {
  const windowModule = await import('data:text/javascript;base64,' + Buffer.from(source('webui/js/message-window.js')).toString('base64'));
  const previous = { no: 1, type: 'agent', heading: 'previous', kvps: { reasoning: 'previous reason' } };
  const current = { no: 3, type: 'agent', heading: 'current', kvps: { reasoning: 'current reason' } };
  const messages = [{ no: 0, type: 'user' }, previous, { no: 2, type: 'user' }, current];
  const units = windowModule.classifyMessageRenderUnits(messages);
  const renderInfo = Symbol('process group');
  let active = true, displayed;
  const sandbox = vm.createContext({
    PROCESS_GROUP_RENDER_INFO: renderInfo, cleanStepTitle: text => text,
    isTurnLive: () => active, preferencesStore: { showToolArgs: false },
    createActionButton: () => null, stepDetailStore: {}, buildDetailPayload() {},
    drawProcessStep: args => { displayed = args.kvps; return {}; },
    copyToClipboard() {}, ttsService: {},
  });
  const messagesSource = source('webui/js/messages.js');
  const start = messagesSource.indexOf('export function drawMessageAgent(');
  const end = messagesSource.indexOf('\n/**\n * @param {MessageHandlerArgs', start);
  vm.runInContext(messagesSource.slice(start, end).replace('export function', 'function'), sandbox);
  const reasoning = 'icon://psychology[Reasoning]';
  const render = (message, group) => {
    sandbox.drawMessageAgent({ ...message, [renderInfo]: group });
    return displayed[reasoning];
  };
  assert.equal(render(previous, units[1].group), undefined, 'old turn reasoning must stay hidden');
  assert.equal(render(current, units[3].group), 'current reason', 'current live reasoning must remain visible');
  active = false;
  assert.equal(render(current, units[3].group), undefined, 'completed turn reasoning must disappear');
  active = true;
  assert.equal(render(current, undefined), 'current reason', 'unknown classification remains conservative');
});

test('status header follows live, idle, and late metric updates', () => {
  const history = { dataset: { turnActive: '1' } };
  const badge = {};
  const value = () => ({ textContent: '' });
  const stepsValue = value(), durationValue = value();
  const metric = val => ({ querySelector: () => val, classList: { add() {}, remove() {} } });
  const stepsMetric = metric(stepsValue), durationMetric = metric(durationValue);
  const metrics = { querySelector: selector => selector === '.metric-steps' ? stepsMetric :
    selector === '.metric-duration' ? durationMetric : null };
  const header = { querySelector: selector => selector === '.step-badge' ? badge :
    selector === '.group-metrics' ? metrics : null };
  const makeStep = (code, ts) => ({ getAttribute: name => name === 'data-step-code' ? code :
    name === 'data-timestamp' ? String(ts) : name === 'data-log-type' ? 'agent' : null,
    querySelector: () => null });
  const steps = [makeStep('GEN', 1000), makeStep('EXE', 4000)];
  const response = { getAttribute: () => null };
  const group = { dataset: { fullAgentSteps: '1', fullStartTimestamp: '1000', fullEndTimestamp: '4000' },
    hasAttribute: () => false, getAttribute: () => null,
    querySelector: selector => selector === '.process-group-header' ? header :
      selector === '.process-group-response' ? response : null,
    querySelectorAll: selector => selector === '.process-step' ? steps : [] };
  const sandbox = vm.createContext({ document: { getElementById: () => history },
    _deferredGroupHeaders: null,
    timeToMs: value => Number(value), formatDuration: value => `${value}ms` });
  vm.runInContext(section(source('webui/js/messages.js'), 'function updateProcessGroupHeader(', '/**\n * Repaint the transcript header'), sandbox);
  sandbox._deferredGroupHeaders = new Set();
  sandbox.updateProcessGroupHeader(group);
  sandbox.updateProcessGroupHeader(group);
  assert.equal(sandbox._deferredGroupHeaders.size, 1, 'staged updates deduplicate by group');
  assert.equal(badge.outerHTML, undefined, 'staged header is not formatted per step');
  sandbox._deferredGroupHeaders = null;
  sandbox.updateProcessGroupHeader(group);
  assert.match(badge.outerHTML, /EXE/, 'live answer must not end the group');
  assert.equal(stepsValue.textContent, '1');
  delete history.dataset.turnActive;
  sandbox.updateProcessGroupHeader(group);
  assert.match(badge.outerHTML, /END/);
  assert.equal(durationValue.textContent, '3000ms');
  group.dataset.turnSteps = '2';
  group.dataset.turnStart = '500';
  group.dataset.turnEnd = '7000';
  sandbox.updateProcessGroupHeader(group);
  assert.equal(stepsValue.textContent, '2');
  assert.equal(durationValue.textContent, '6500ms');
  group.dataset.turnFinal = '0';
  sandbox.updateProcessGroupHeader(group);
  assert.doesNotMatch(badge.outerHTML, /END/, 'earlier segment must not report turn completion');
  group.dataset.turnFinal = '1';
  group.dataset.turnCurrent = '0';
  history.dataset.turnActive = '1';
  sandbox.updateProcessGroupHeader(group);
  assert.match(badge.outerHTML, /END/, 'historical final remains END during a later live turn');
  steps.length = 0;
  sandbox.updateProcessGroupHeader(group);
  assert.equal(stepsValue.textContent, '2', 'answer-only final group retains turn step count');
  assert.equal(durationValue.textContent, '6500ms', 'answer-only final group retains turn duration');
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

test('incremental summary updates mounted groups and revises prior segment status', () => {
  const groups = [
    { dataset: { renderGroupKey: 'a' } },
    { dataset: { renderGroupKey: 'b' } },
  ];
  const states = new Map([
    ['a', { group: { turnFinal: false, turnCurrent: true } }],
    ['b', { group: { turnFinal: true, turnCurrent: true, turnSteps: 2, turnStart: 100, turnEnd: 120 } }],
  ]);
  const repainted = [];
  const sandbox = vm.createContext({ _renderedProcessGroupPages: states,
    updateProcessGroupHeader: group => repainted.push(group.dataset.renderGroupKey) });
  vm.runInContext(section(source('webui/js/messages.js'), 'function applyProcessGroupSummary(', 'function updateProcessGroupPagingControls('), sandbox);
  sandbox.updateProcessGroupSummaries({ querySelectorAll: () => groups });
  assert.equal(groups[0].dataset.turnFinal, '0');
  assert.equal(groups[1].dataset.turnSteps, '2');
  assert.equal(groups[1].dataset.turnStart, 100);
  assert.equal(groups[1].dataset.turnEnd, 120);
  assert.deepEqual(repainted, ['a', 'b']);
  sandbox.updateProcessGroupSummaries({ querySelectorAll: () => groups });
  assert.equal(repainted.length, 2, 'unchanged summaries must not repaint');
});

test('a root response completes its GEN group even when a model setup card is the DOM tail', () => {
  const renderKey = Symbol();
  const info = { id: 'turn', key: 'process:turn' };
  const badge = {};
  let shiny = true, response;
  const group = {
    dataset: {}, classList: { contains: () => false }, hasAttribute: () => false, getAttribute: () => null,
    appendChild: child => { response = child; },
    querySelector: selector => selector === '.process-group-response' ? response
      : selector === '.process-group-header' ? { querySelector: name => name === '.step-badge' ? badge : null } : null,
    querySelectorAll: selector => selector === '.step-title.shiny-text'
      ? [{ classList: { remove: () => { shiny = false; } } }] : [],
  };
  const sandbox = vm.createContext({
    PROCESS_GROUP_RENDER_INFO: renderKey,
    getLastProcessGroup: () => null,
    getOrCreateProcessGroup: (_id, _allowComplete, received) => { assert.equal(received, info); return group; },
    getChatHistoryElementById: () => null,
    getOrCreateMessageContainer: () => assert.fail('response missed its GEN group'),
    document: { createElement: () => ({ classList: { add() {} }, getAttribute: () => null }), getElementById: () => null },
    preferencesStore: { detailMode: 'collapsed' }, _drawMessage: () => ({}),
    setupCollapsible() {}, isMassRender: () => false, timeToMs: () => 0, _deferredGroupHeaders: null,
  });
  const text = source('webui/js/messages.js');
  vm.runInContext(section(text, 'export function drawMessageResponse(', 'export function drawMessageModelSetupGate(')
    + section(text, 'function updateProcessGroupHeader(', '// manually complete last process group'), sandbox);
  sandbox.drawMessageResponse({ id: 'response', content: '', [renderKey]: info });
  assert.equal(shiny, false);
  assert.match(badge.outerHTML, /END/);
});

// message actions and components
import { store as imageViewerStore } from "../components/modals/image-viewer/image-viewer-store.js";
import { marked } from "../vendor/marked/marked.esm.js";
import { store as _messageResizeStore } from "/components/messages/resize/message-resize-store.js"; // keep here, required in html
import { store as attachmentsStore } from "/components/chat/attachments/attachmentsStore.js";
import { ttsService } from "/js/tts-service.js";
import {
  createActionButton,
  copyToClipboard,
  syncActionButtons,
} from "/components/messages/action-buttons/simple-action-buttons.js";
import { store as stepDetailStore } from "/components/modals/process-step-detail/step-detail-store.js";
import { store as preferencesStore } from "/components/sidebar/bottom/preferences/preferences-store.js";
import {
  formatDateTime,
  formatDuration,
  getUserHour12,
  getUserTimezone,
} from "./time-utils.js";
import { Scroller, cancelPendingScroll } from "./scroller.js";
import { createRenderCache, messageRenderSignature } from "./message-render-cache.js";
import { timeToMs } from "./time-parse.js";
import {
  MessageWindow,
  PROCESS_STEP_TYPES,
  classifyMessageRenderUnits,
  getMessageCacheKey,
} from "./message-window.js";
import { callJsExtensions, hasJsExtensions } from "/js/extensions.js";
import { addBlankTargetsToLinks } from "/js/html-links.js";
import { sanitizeHtml } from "/js/safe-markdown.js";
import { createThreeBubbleLoader } from "/js/loading-indicators.js";
import { measureMessageCollapseOverflow } from "./message-collapse.js";
import {
  getCurrentStep,
  isAtLiveTail,
  isGroupComplete,
} from "/components/messages/process-group/process-group-dom.js";

// Delay before collapsing previous steps when a new step is added
const STEP_COLLAPSE_DELAY = {
  agent: 2000,
  other: 4000, // tools should stay longer as next gen step is placed quickly
};
// delay collapse when hovering
const STEP_COLLAPSE_HOVER_DELAY_MS = 5000;
// Steps kept visible per process group before "Show more" appears. 50 forced a
// paging affordance onto ordinary long transcripts (a 57-step chat hit it), and
// every crossing of the cap cost a paging refresh. 200 keeps real chats whole.
const PROCESS_GROUP_STEP_PAGE_SIZE = 50;
const PROCESS_GROUP_RENDER_INFO = Symbol("processGroupRenderInfo");

// Turn status: exactly one big status row per user turn, keyed by the user
// message identity (never by a run or a response). Every root response splits
// the process runs around it; the runs themselves are plain disclosures.
const TURN_STATUS_TICK_MS = 1000;
const TURN_STOP_CONTENT = /agent process stopped|stopped by the user/i;
const TURN_STATUS_LABELS = Object.freeze({
  running: "Running",
  completed: "Completed",
  stopped: "Stopped",
  ended: "Ended",
});

let _messageProcessGroups = new WeakMap();
let _messageIsProcessStep = new WeakSet();
const _pluginGroupCompletion = new WeakMap();
let _processStepTypes = PROCESS_STEP_TYPES;
const _processGroupStepLimits = new Map();
// Replay-only pages retain exact hidden identities as the live log grows.
const _replayHiddenSteps = new Map();
let _renderedProcessGroupPages = new Map();
let _messageTurnInfosByKey = new Map();
let _messageCurrentTurnKey = null;
// Post-final rows split into housekeeping (hidden) and meaningful content
// (rendered as a standalone row). Never filter by type class alone.
let _postFinalHousekeepingKeys = new Set();
let _postFinalStandaloneMessages = new WeakSet();
let _turnStatusTicker = null;
// Bound on automatic older-page fill: stop retrying when a load makes no
// progress, so an exhausted/overlapping server cursor cannot spin.
let _windowFillState = { size: -1, visibleStart: -1, attempts: 0 };
// Frame that re-arms native scroll anchoring after a window swap. Canceled by
// the next swap so a stale frame cannot re-enable it mid-rebuild.
let _messageWindowAnchorGuardFrame = 0;
// Monotonic swap id; a re-arm frame only restores anchoring while it still owns
// the guard, so an older rebuild cannot re-enable it during a newer swap.
let _messageWindowAnchorGuardToken = 0;

/**
 * Content that can actually render as prose. The canonical native envelope
 * carries `tool_name` plus an object `tool_args`; that payload is never
 * user-visible text and must not make a run substantive. A content-only JSON
 * object with an incidental `arguments`, `args`, or `tool_name` key is ordinary
 * content and stays renderable.
 */
function isRenderableAgentContent(content) {
  const text = String(content ?? "").trim();
  if (!text) return false;
  if (/^[\[{]/.test(text)) {
    try {
      const parsed = JSON.parse(text);
      if (
        parsed &&
        typeof parsed === "object" &&
        !Array.isArray(parsed) &&
        typeof parsed.tool_name === "string" &&
        parsed.tool_name &&
        parsed.tool_args &&
        typeof parsed.tool_args === "object" &&
        !Array.isArray(parsed.tool_args)
      ) {
        return false;
      }
    } catch {
      // Not JSON: ordinary prose.
    }
  }
  return true;
}

/** A generation row is substantive when it carries renderable content or payload. */
function agentRowHasPayload(message) {
  if (isRenderableAgentContent(message?.content)) return true;
  const kvps = message?.kvps;
  if (!kvps || typeof kvps !== "object") return false;
  if (String(kvps.reasoning ?? "").trim()) return true;
  if (String(kvps.thoughts ?? "").trim()) return true;
  const tool = String(kvps.tool_name ?? "");
  return Boolean(tool && tool !== "response");
}

// Positive-only housekeeping: no invented phrase blacklist. A warning, error,
// plugin or info row that merely repeats a lifecycle phrase must stay visible.
function isPostFinalHousekeeping(message) {
  const type = String(message?.type || "");
  if (type === "agent") return !agentRowHasPayload(message);
  const content = String(message?.content ?? "")
    .replace(/\s+/g, " ")
    .trim();
  const heading = String(message?.heading ?? "")
    .replace(/\s+/g, " ")
    .trim();
  // Empty bookkeeping shells have no user-visible payload.
  if (!content && !heading) return true;
  // Durable legacy stop invariant only: info + finished + exact source text.
  // Headless structured Stop emits no info row, so nothing else is assumed.
  return (
    type === "info" &&
    message?.kvps?.finished === true &&
    content === "Agent process stopped."
  );
}

/**
 * Map the classifier's authoritative `unit.turn` summary to the renderer's
 * status fields. Steps/start/end/state are computed once over the full
 * MessageWindow cache, never re-aggregated here.
 */
function collectTurnInfos(messages, units) {
  const infos = new Map();
  const byIndex = new Array(messages.length);
  units.forEach((unit, index) => {
    const turn = unit?.turn;
    if (!turn || turn.key == null) return;
    const key = String(turn.key);
    byIndex[index] = key;
    if (infos.has(key)) return;
    const state = typeof turn.state === "string" ? turn.state : null;
    const stopped =
      turn.stopped === undefined ? state === "stopped" : Boolean(turn.stopped);
    // `final` means the real `response_completed_at` row is already cached even
    // if the last liveness summary still said running. Once the turn is no
    // longer live that marker is decisive, so the label cannot flicker through
    // `Ended` between the final push and the next summary.
    const finalSeen = Boolean(turn.final);
    infos.set(key, {
      key,
      userNo: Number(turn.userNo) || 0,
      current: Boolean(turn.current),
      start: turn.start ?? null,
      end: turn.end ?? null,
      last: turn.last ?? turn.end ?? turn.start ?? null,
      steps: Math.max(0, Number(turn.steps) || 0),
      stopped,
      completed: stopped
        ? false
        : turn.completed === undefined
        ? state === "completed" || finalSeen
        : Boolean(turn.completed) || finalSeen,
      streaming: false,
      partial: turn.partial === true || turn.stepsExact === false,
      serverExact: turn.stepsExact === true,
      warningCount: Math.max(0, Number(turn.warningSteps) || 0),
      infoCount: Math.max(0, Number(turn.infoSteps) || 0),
    });
  });
  return { infos, byIndex };
}

function getMessageRenderUnitKeys(messages) {
  _messageProcessGroups = new WeakMap();
  _messageIsProcessStep = new WeakSet();
  const units = classifyMessageRenderUnits(messages, _processStepTypes);
  const { infos, byIndex } = collectTurnInfos(messages, units);
  _messageTurnInfosByKey = infos;
  _messageCurrentTurnKey = null;
  _postFinalHousekeepingKeys = new Set();
  _postFinalStandaloneMessages = new WeakSet();
  units.forEach((unit, index) => {
    if (!unit?.afterFinal) return;
    const message = messages[index];
    if (isPostFinalHousekeeping(message)) {
      const key = getMessageCacheKey(message);
      if (key) _postFinalHousekeepingKeys.add(key);
    } else {
      // Failures, safety warnings, delayed tool results and plugin output after
      // a final still matter: render them as standalone rows, never as a new
      // run disclosure and never as a second status.
      _postFinalStandaloneMessages.add(message);
    }
  });
  for (const info of infos.values()) {
    if (info.current) _messageCurrentTurnKey = info.key;
  }
  const groupStates = new Map();
  const lastFinalIndexByTurn = new Map();
  units.forEach((unit, index) => {
    const message = messages[index];
    const type = String(message?.type || "");
    if (
      type === "response" &&
      Number(message?.agentno || 0) === 0 &&
      message?.kvps?.response_completed_at != null
    ) {
      lastFinalIndexByTurn.set(byIndex[index], index);
    }
    if (!unit.group) return;
    const turnKey = byIndex[index] || null;
    if (!groupStates.has(unit.group)) {
      groupStates.set(unit.group, {
        turnKey,
        firstIndex: index,
        substantive: false,
        hasAgent: false,
      });
    }
    const state = groupStates.get(unit.group);
    if (type === "agent") {
      state.hasAgent = true;
      if (agentRowHasPayload(message)) state.substantive = true;
    } else if (
      !["info", "util", "warning", "rate_limit", "response"].includes(type)
    ) {
      state.substantive = true;
    }
    _messageProcessGroups.set(message, unit.group);
    if (unit.isStep) _messageIsProcessStep.add(message);
    if (turnKey) unit.group.turnKey = turnKey;
  });
  for (const [group, state] of groupStates) {
    const finalIndex = state.turnKey
      ? lastFinalIndexByTurn.get(state.turnKey)
      : undefined;
    // A run that starts after its turn's finished final and contains only
    // bookkeeping rows must not render an empty trailing disclosure.
    if (
      finalIndex !== undefined &&
      state.firstIndex > finalIndex &&
      !state.substantive
    ) {
      group.trailingOnly = true;
    }
    // A run holding only generation rows with no reasoning/tool payload is an
    // empty model iteration, not a user-visible step run. Keep the DOM for
    // plugins; never mint a phantom disclosure for an answer-only turn.
    if (state.hasAgent && !state.substantive) group.emptyRun = true;
  }
  // One unit PER RAW ROW. Expanding every boundary to its whole process group
  // made an oversized run look fully loaded (hasOlder false, next page
  // unreachable) while its DOM was still capped. Run identity stays in `group`;
  // the group-local pager bounds the run's DOM separately.
  return messages.map(
    (message, index) => `unit:${getMessageCacheKey(message) || `anonymous:${index}`}`,
  );
}

// dom references
let _chatHistory = null;

// state vars
let _massRender = false;
let _windowedRender = false;
let _deferredGroupHeaders = null;
let _scrollOnNextProcessGroup = null;
const _messageWindow = new MessageWindow({
  getUnitKeys: getMessageRenderUnitKeys,
});
let _messageWindowRenderPromise = null;
let _messageWindowIntentEpoch = 0;
let _messageRenderQueue = Promise.resolve();
let _messageRenderGeneration = 0;
let _messageWindowHistory = null;
let _messageWindowScrollFrame = null;
let _lastMessageWindowScrollTop = 0;
let _messageWindowFollowTail = true;
let _messageWindowPinnedUp = false;
let _messageWindowLoadingDirection = null;
let _messageWindowSuppressScrollEvents = false;
let _messageWindowPointerActive = false;
let _messageWindowUserScrollUntil = 0;
let _messageWindowResizeObserver = null;

// Leave a small tolerance for fractional scroll positions and the passive
// boundary indicator, but do not swap pages while the user is still reading.
const MESSAGE_WINDOW_BOUNDARY_TOLERANCE_PX = 48;
const MESSAGE_WINDOW_TAIL_TOLERANCE_PX = 80;
const MESSAGE_WINDOW_USER_SCROLL_GRACE_MS = 1200;
const LAZY_MESSAGE_PREVIEW_CHARS = 6000;
const DEFERRED_REPLAY_ENTRY_THRESHOLD = 30;
const DEFERRED_REPLAY_TEXT_THRESHOLD = 50000;

/**
 * @typedef {object} MessageHandlerArgs
 * @property {number} [no]
 * @property {string | number} id
 * @property {string} type
 * @property {string | undefined} [heading]
 * @property {string | undefined} [content]
 * @property {object | undefined} [kvps]
 * @property {number | undefined} [timestamp]
 * @property {number} [agentno]
 */

/**
 * @typedef {{ element: Element } & Record<string, any>} MessageHandlerResult
 */

/**
 * @typedef {object} SetMessageResult
 * @property {IArguments} args
 * @property {MessageHandlerResult} result
 */

/**
 * @typedef {(args: MessageHandlerArgs & Record<string, any>) => (MessageHandlerResult|Promise<MessageHandlerResult>)} MessageHandler
 */

/**
 * @typedef {object} ProcessStepArgs
 * @property {string | number} id
 * @property {string} title
 * @property {string} code
 * @property {string[] | undefined} [classes]
 * @property {any} [kvps]
 * @property {string | undefined} [content]
 * @property {string[] | undefined} [contentClasses]
 * @property {Element[] | undefined} [actionButtons]
 * @property {any} log
 * @property {boolean} [allowCompletedGroup]
 */

export function scrollOnNextProcessGroup() {
  _scrollOnNextProcessGroup = "wait";
}

// handlers for log message rendering
export const BUILTIN_MESSAGE_HANDLERS = Object.freeze({
  user: drawMessageUser,
  agent: drawMessageAgent,
  response: drawMessageResponse,
  tool: drawMessageTool,
  mcp: drawMessageMcp,
  subagent: drawMessageSubagent,
  warning: drawMessageWarning,
  rate_limit: drawMessageWarning,
  error: drawMessageError,
  info: drawMessageInfo,
  util: drawMessageUtil,
  hint: drawMessageHint,
  model_setup_gate: drawMessageModelSetupGate,
});

function createSafeHandler(handler, fallbackHandler, type) {
  const safeHandler = async function (args) {
    try {
      const result = await handler(args);
      if (result && (result.element || result instanceof Element)) {
        return result.element ? result : { element: result };
      }
      console.warn(
        `[messages] Custom handler for "${type}" returned invalid result (missing element). Falling back to default renderer.`
      );
    } catch (err) {
      console.error(`[messages] Error in custom handler for "${type}":`, err);
    }

    try {
      if (typeof fallbackHandler === "function") {
        const fallbackResult = await fallbackHandler(args);
        if (fallbackResult && (fallbackResult.element || fallbackResult instanceof Element)) {
          return fallbackResult.element ? fallbackResult : { element: fallbackResult };
        }
      }
    } catch (fallbackErr) {
      console.error(`[messages] Fallback handler for "${type}" failed:`, fallbackErr);
    }

    return drawClientTextFallback(args);
  };
  safeHandler.__customHandler = handler;
  safeHandler.__fallbackHandler = fallbackHandler;
  return safeHandler;
}

/**
 * Returns a message renderer for a given log message type.
 *
 * The returned handler has the same input object shape as `setMessage(...)` passes through
 * and may return a rich object `{ element, actionButtons?, ...additional }`.
 *
 * @param {string} type
 * @returns {Promise<MessageHandler>}
 */
export async function getMessageHandler(type) {
  const defaultHandler = BUILTIN_MESSAGE_HANDLERS[type];
  const extData = {
    type,
    defaultHandler: defaultHandler || drawMessageTool,
    handler: undefined,
  };
  await callJsExtensions("get_message_handler", extData);
  if (typeof extData.handler === "function") {
    return createSafeHandler(extData.handler, defaultHandler || drawMessageTool, type);
  }
  if (defaultHandler) return defaultHandler;
  return drawMessageTool;
}

// entrypoint called from poll/WS communication, this is how all messages are rendered and updated
// input is raw log format
export function setMessages(messages) {
  const generation = _messageRenderGeneration;
  const task = _messageRenderQueue.then(
    () => setMessagesNow(messages, generation),
    () => setMessagesNow(messages, generation),
  );
  _messageRenderQueue = task.catch(() => undefined);
  return task;
}

async function setMessagesNow(messages, generation) {
  if (generation !== _messageRenderGeneration) return null;
  messages = normalizeMessages(messages);
  const context = { processStepTypes: new Set(PROCESS_STEP_TYPES) };
  await callJsExtensions("get_process_step_types", context);
  const types = _messageWindow.messageTypes;
  for (const message of messages) types.add(String(message.type || ""));
  for (const type of types) {
    if (!context.processStepTypes.has(type) && await getMessageHandler(type) === drawMessageTool) {
      context.processStepTypes.add(type);
    }
  }
  if (generation !== _messageRenderGeneration) return null;
  _processStepTypes = context.processStepTypes;
  const history = getChatHistoryEl();
  const followTail = shouldFollowMessageTail();

  const addedMessageKeys = _messageWindow.merge(messages, { followTail });
  bindMessageWindow(history);
  if (_messageWindowRenderPromise) await _messageWindowRenderPromise;

  const initialWindow =
    _messageWindow.size > 0 && !history?.querySelector(".message-group");
  // Every incremental window starts at item 0, so `messages[0].no === 0` is NOT
  // proof of a full snapshot. Treating it as one re-rendered the whole pane on
  // ordinary delta pushes (the reported "semi-reload"); only an empty render or
  // a compacted tail may rebuild the window.
  if (initialWindow && _messageWindowFollowTail) _messageWindow.showTail(initialTailCount(history));
  const compactedTail = _messageWindow.compactTailIfNeeded();
  const windowMessages = _messageWindow.visibleMessages();
  const cappedProcessGroupUpdate = hasCappedProcessGroupUpdate(
    messages,
    windowMessages,
    addedMessageKeys,
  );
  // A capped process group is refreshed in place by
  // updateProcessGroupPagingControls() below, so it must not force a full
  // window rebuild on every push of a long turn.
  if (initialWindow || compactedTail) {
    const intentEpoch = _messageWindowIntentEpoch;
    // The initial window must commit even if the reader acted while it rendered;
    // the refill below respects that intent epoch instead.
    const result = await renderMessageWindow({
      preserveScroll: !initialWindow && !followTail,
      generation,
    });
    if (initialWindow && result) scheduleTailFill(history, generation, intentEpoch);
    updateTurnStatuses(history);
    scheduleWindowFill(history, generation);
    return result;
  }

  // A capped process group does NOT need a full window rebuild, but the step
  // filter must still be applied: `getProcessGroupRenderMessages` drops the oldest
  // `hidden` steps of each capped group AND repopulates `_renderedProcessGroupPages`
  // (which `updateProcessGroupPagingControls` reads). Passing raw `messages` here
  // rendered every step of a capped group and handed the paging controls a stale
  // map, so "Show more" could vanish or report the wrong count.
  const renderMessages = getProcessGroupRenderMessages(windowMessages);

  // A message older than what is already on screen must never be appended to the
  // last group: `appendToMessageGroup` only appends, so a re-created (pruned or
  // re-sent) earlier row — typically the previous turn's answer — would render
  // *below* the current turn's steps and read as if the new process had already
  // answered. Rebuild the window in log order instead; that path sorts by unit.
  // The check runs on the *filtered* render set: paged-away steps of a capped
  // group never get DOM nodes, so testing raw window messages would report
  // "out of order" on every push of a long turn.
  if (hasOutOfOrderRender(renderMessages, history)) {
    const rebuilt = await renderMessageWindow({
      preserveScroll: !followTail,
      generation,
    });
    updateTurnStatuses(getChatHistoryEl());
    scheduleWindowFill(getChatHistoryEl(), generation);
    return rebuilt;
  }

  const rendered = await renderMessageBatch(renderMessages, {
    virtualizeOffscreen: true,
    windowedRender: false,
    generation,
  });
  if (cappedProcessGroupUpdate || _replayHiddenSteps.size) updateProcessGroupPagingControls(getChatHistoryEl());
  else updateProcessGroupSummaries(getChatHistoryEl());
  updateTurnStatuses(getChatHistoryEl());
  scheduleWindowFill(getChatHistoryEl(), generation);
  return rendered;
}

/**
 * Merge already-loaded older log items without resetting the window.
 * The old loader called resetMessageRenderState(), which dropped the rendered
 * tail and killed the "newer" affordance.
 */
export function mergeOlderMessages(messages) {
  if (!Array.isArray(messages) || !messages.length) {
    return Promise.resolve(false);
  }
  // Serialize the cache merge + rebuild with every other window mutation, but
  // never hold the queue while the HTTP page is in flight (the caller does that
  // outside the queue).
  const generation = _messageRenderGeneration;
  const task = _messageRenderQueue.then(async () => {
    if (generation !== _messageRenderGeneration) return false;
    _messageWindow.merge(normalizeMessages(messages));
    // Older rows land above the viewport: compensate by the height they add so
    // the reader keeps looking at the same text.
    await renderMessageWindow({
      preserveScroll: true,
      prepend: true,
      generation,
    });
    updateTurnStatuses(getChatHistoryEl());
    scheduleWindowFill(getChatHistoryEl(), generation);
    return generation === _messageRenderGeneration;
  });
  _messageRenderQueue = task.catch(() => undefined);
  return task;
}

/**
 * Rebuild the visible window after a preference that changes how messages are
 * drawn (tool args, detail emphasis). Reuse is unsafe here: the retained
 * elements were painted under the old preference. `renderMessageWindow` already
 * forces a mass render, so this is a full, scroll-preserving repaint.
 */
/**
 * Remove reasoning rows left over from a finished turn.
 *
 * `drawMessageAgent` promotes `kvps.reasoning` into a visible row only while
 * `data-turn-active` is set. On the turn-end transition nothing re-renders, so
 * the row used to stay in the transcript (measured 2,106 chars). Deleting the
 * tagged rows is O(rows-1) instead of a full window rebuild: `rerenderVisible-
 * Messages()` sets `forceMassRender`, which bypasses the reuse cache and
 * re-parses every visible answer (890 KB of markdown on a large chat).
 *
 * A later rebuild still gets it right because `turnLive` is in the render
 * signature (message-render-cache.js).
 */
export function dropLiveReasoningRows() {
  const history = getChatHistoryEl();
  if (!history) return 0;
  let removed = 0;
  // `row.dataset.liveReasoning` serialises to the attribute `data-live-reasoning`.
  history.querySelectorAll(".kvps-row[data-live-reasoning]")
    .forEach((row) => {
      const table = row.closest("table.msg-kvps");
      row.remove();
      removed += 1;
      // An empty table leaves a stray gap; drop it too.
      if (table && !table.querySelector(".kvps-row")) table.remove();
    });
  return removed;
}

export function rerenderVisibleMessages() {
  // Must be QUEUED like every other mutating entry point (`setMessages`,
  // `loadAdjacentMessageWindow`, `showMoreProcessGroupSteps`). `renderMessageWindow`
  // only coalesces other rebuilds via `_messageWindowRenderPromise`; it does not
  // wait for a `setMessagesNow` batch that is mid-loop. Running this directly let a
  // rebuild replace `#chat-history` while a batch was still appending elements
  // painted under the OLD preference.
  const generation = _messageRenderGeneration;
  const task = _messageRenderQueue.then(() => {
    if (generation !== _messageRenderGeneration) return null;
    _renderCache.clear();
    if (!_messageWindow.size) return null;
    return renderMessageWindow({ preserveScroll: true, generation });
  });
  _messageRenderQueue = task.catch(() => undefined);
  return task;
}

export function resetMessageRenderState({ clearDom = true } = {}) {
  _messageRenderGeneration += 1;
  // Detach the queue: a stale task may still be awaiting a page fetch or a
  // render for the OLD context, and every queued task re-checks the generation
  // before touching the window. Chaining the new context behind it left the new
  // transcript empty until the old HTTP request fulfilled (A -> B -> A).
  _messageRenderQueue = Promise.resolve();
  _renderCache.clear();
  _messageWindow.reset([]);
  stopTurnStatusTicker();
  _messageTurnInfosByKey = new Map();
  _messageCurrentTurnKey = null;
  _postFinalHousekeepingKeys = new Set();
  _postFinalStandaloneMessages = new WeakSet();
  _windowFillState = { size: -1, visibleStart: -1, attempts: 0 };
  _massRender = false;
  _windowedRender = false;
  _scrollOnNextProcessGroup = null;
  _messageWindowFollowTail = true;
  _messageWindowPinnedUp = false;
  _messageWindowLoadingDirection = null;
  _messageWindowSuppressScrollEvents = false;
  _messageWindowPointerActive = false;
  _messageWindowUserScrollUntil = 0;
  _messageWindowResizeObserver?.disconnect();
  _messageWindowResizeObserver = null;
  _processGroupStepLimits.clear();
  _replayHiddenSteps.clear();
  _renderedProcessGroupPages.clear();

  const history = document.getElementById("chat-history") || getChatHistoryEl();
  if (history) cancelPendingScroll(history);
  if (clearDom && history) history.replaceChildren();
  if (history) {
    delete history.dataset.messageWindowStart;
    delete history.dataset.messageWindowEnd;
    delete history.dataset.messageWindowTotal;
  }
}

function normalizeMessages(messages) {
  const normalized = Array.isArray(messages) ? [...messages].filter(Boolean) : [];
  normalized.sort(
    (a, b) =>
      (a.no ?? Number.MAX_SAFE_INTEGER) -
      (b.no ?? Number.MAX_SAFE_INTEGER),
  );
  return normalized;
}

async function renderMessageWindow({
  preserveScroll = true,
  prepend = false,
  generation = _messageRenderGeneration,
  intentEpoch = null,
} = {}) {
  // An in-flight rebuild may have been started for a DIFFERENT window — raising a
  // page limit ("Show more") or shifting the window while a push-triggered rebuild
  // runs. Returning that promise silently dropped the new request, so the button
  // appeared dead. Wait for it and then run a fresh rebuild.
  if (_messageWindowRenderPromise) {
    await _messageWindowRenderPromise;
    if (generation !== _messageRenderGeneration) return null;
  }

  const renderPromise = (async () => {
    const history = getChatHistoryEl();
    if (!history) return null;
    const stagingHistory = createMessageWindowStagingHistory(history);
    // Identifies the swap that owns the current inline guard. A queued rebuild
    // cannot start before this render resolves, but it can swap before this
    // render's re-arm frame fires; the token keeps the older frame from
    // re-enabling native anchoring in the middle of the newer swap.
    let anchorGuardToken = 0;

    _messageWindowSuppressScrollEvents = true;
    cancelPendingScroll(history);
    // The swap removes every node, so the browser's anchor disappears mid-rebuild;
    // this path restores offsets explicitly, and letting anchoring also run fought
    // the restore.
    _messageWindowResizeObserver?.disconnect();
    try {
      const anchor = preserveScroll
        ? captureMessageWindowAnchor(history)
        : null;
      // Raw fallback for when the identity anchor cannot be re-found after the
      // rebuild (a group whose key changed, a window edge moving). Without it
      // `replaceChildren` leaves scrollTop at 0 and the view teleports to the
      // top of the chat -- the "scroll jumps to an earlier response" report.
      const preservedScrollTop = preserveScroll ? history.scrollTop : 0;
      // Inserting an older page above the viewport must move the offset by the
      // height that page added; reusing the raw offset shows a page earlier (the
      // "scroll teleports somewhere random" report).
      const preservedScrollHeight = preserveScroll ? history.scrollHeight : 0;
      const windowMessages = _messageWindow.visibleMessages();
      if (!history.querySelector('.message-group') && history.dataset.turnActive !== '1' &&
          preferencesStore.detailMode !== 'collapsed') {
        initializeReplayPages(windowMessages, history.clientHeight);
      }
      const renderMessages = getProcessGroupRenderMessages(windowMessages);
      const expansionState = captureMessageExpansionState(history, renderMessages);
      _chatHistory = stagingHistory;
      const context = await renderMessageBatch(renderMessages, {
        forceHistoryEmpty: true,
        forceMassRender: true,
        suppressScroll: preserveScroll,
        windowedRender: shouldDeferReplayDetails(renderMessages),
        windowRebuild: true,
        generation,
      });

      if (generation !== _messageRenderGeneration) {
        return null;
      }

      updateProcessGroupPagingControls(stagingHistory);
      await restoreMessageExpansionState(stagingHistory, expansionState);
      await nextAnimationFrame();

      if (generation !== _messageRenderGeneration) return null;
      if (intentEpoch !== null && intentEpoch !== _messageWindowIntentEpoch) {
        _renderCache.clear();
        refreshMessageWindowResizeObserver(history);
        return null;
      }

      const stagedDetailRaced = stagedDetailModeRaced(
        preferencesStore.detailMode,
        stagingHistory.dataset.detailMode,
      );
      if (
        stagedDetailRaced &&
        typeof preferencesStore.applyCurrentDetailMode === "function"
      ) {
        // A preference click can land while the clone renders. Re-apply the
        // authoritative mode to the staged nodes so the commit carries the
        // latest expansion. Normal rebuilds never pay this second pass, and a
        // manual expansion is untouched when the mode did not change.
        for (let attempt = 0; attempt < 2; attempt += 1) {
          await preferencesStore.applyCurrentDetailMode(stagingHistory);
          if (
            preferencesStore.detailMode === stagingHistory.dataset.detailMode
          ) {
            break;
          }
        }
        if (generation !== _messageRenderGeneration) return null;
        if (intentEpoch !== null && intentEpoch !== _messageWindowIntentEpoch) {
          _renderCache.clear();
          refreshMessageWindowResizeObserver(history);
          return null;
        }
      }

      _messageWindowResizeObserver?.disconnect();
      stagingHistory
        .querySelectorAll(".message-container")
        .forEach((element) => element.classList.add("message-window-restored"));
      const stagedChildren = Array.from(stagingHistory.childNodes);
      const stagedWindowState = {
        messageWindowStart: stagingHistory.dataset.messageWindowStart,
        messageWindowEnd: stagingHistory.dataset.messageWindowEnd,
        messageWindowTotal: stagingHistory.dataset.messageWindowTotal,
      };
      stagingHistory.remove();
      _chatHistory = history;

      // Native anchoring cannot survive a swap that replaces every node: the
      // browser's anchor is inside the removed subtree, and letting it also run
      // fought the explicit anchor-key / pixel restore below (the view jumped
      // both ways). Disable it for the swap, restore the offset ourselves, and
      // re-arm it one frame after the offsets are final.
      anchorGuardToken = ++_messageWindowAnchorGuardToken;
      history.style.overflowAnchor = "none";
      if (_messageWindowAnchorGuardFrame) {
        cancelAnimationFrame(_messageWindowAnchorGuardFrame);
        _messageWindowAnchorGuardFrame = 0;
      }
      history.replaceChildren(...stagedChildren);
      copyMessageWindowDataset(history, stagedWindowState);
      if (stagedDetailRaced) {
        // The clone is a snapshot and must never overwrite the live preference.
        // The preference store is authoritative; settle CSS before scroll math.
        const liveDetailMode = preferencesStore.detailMode;
        if (typeof liveDetailMode === "string" && liveDetailMode) {
          history.dataset.detailMode = liveDetailMode;
        }
      }

      // Apply the preserved offset. The pixel fallback must be RE-applied after
      // layout settles: right after `replaceChildren` the new window has not yet
      // laid out images/collapsed details, so clamping against that transient
      // `scrollHeight` locked in a too-small scrollTop even after content
      // appeared (`scrollTop` stayed 261 while `scrollHeight` grew to 3520).
      const applyPixelOffset = () => {
        const maxTop = Math.max(0, history.scrollHeight - history.clientHeight);
        const addedAbove = prepend
          ? Math.max(0, history.scrollHeight - preservedScrollHeight)
          : 0;
        history.scrollTop = Math.min(preservedScrollTop + addedAbove, maxTop);
      };
      const restoreScroll = () => {
        if (anchor && restoreMessageWindowAnchor(history, anchor)) return true;
        if (preserveScroll) {
          applyPixelOffset();
          return false; // pixel offset is provisional until layout settles
        }
        return false;
      };

      let anchorRestored = restoreScroll();
      if (!anchorRestored && !_messageWindowPinnedUp && _messageWindow.isAtTail() && _messageWindowFollowTail) {
        history.scrollTop = history.scrollHeight;
      }

      await nextAnimationFrame();
      if (generation !== _messageRenderGeneration) return null;
      refreshCollapsibleMessageOverflow(history);
      resumeCurrentDetailCollapse(history);
      if (intentEpoch !== null && intentEpoch !== _messageWindowIntentEpoch) {
        context.history = history;
        context.mainScroller = null;
        refreshMessageWindowResizeObserver(history);
        return context;
      }
      // ALWAYS re-apply once layout settles, not only when the first attempt
      // failed. The rebuild inserts nodes into a detached staging element, so at
      // first paint the window is still collapsed (`scrollHeight === clientHeight`);
      // both the anchor delta and the pixel clamp were computed against that
      // transient geometry and left the view at the wrong offset once the real
      // content height appeared (measured: scrollTop 0 with scrollHeight 563,
      // growing to 2144).
      anchorRestored = restoreScroll() || anchorRestored;
      if (!anchorRestored && preserveScroll) {
        applyPixelOffset();
      }
      if (!anchorRestored && !_messageWindowPinnedUp && _messageWindow.isAtTail() && _messageWindowFollowTail) {
        history.scrollTop = history.scrollHeight;
      }

      context.history = history;
      context.mainScroller = null;
      refreshMessageWindowResizeObserver(history);
      return context;
    } finally {
      stagingHistory.remove();
      _chatHistory = history;
      _lastMessageWindowScrollTop = history.scrollTop;
      _messageWindowSuppressScrollEvents = false;
      if (generation === _messageRenderGeneration) {
        scheduleWindowFill(history, generation);
      }
      // Re-arm native anchoring only after the restored offsets are in place. A
      // second compensation pass here would fight the anchor restore above, and a
      // newer swap (already holding the guard) must not lose it to this frame.
      _messageWindowAnchorGuardFrame = requestAnimationFrame(() => {
        _messageWindowAnchorGuardFrame = 0;
        if (anchorGuardToken !== _messageWindowAnchorGuardToken) return;
        history.style.overflowAnchor = "";
      });
    }
  })();

  _messageWindowRenderPromise = renderPromise;
  try {
    return await renderPromise;
  } finally {
    // Only clear OUR promise: a queued rebuild may already have installed its own.
    if (_messageWindowRenderPromise === renderPromise) {
      _messageWindowRenderPromise = null;
    }
  }
}

function shouldDeferReplayDetails(messages) {
  if (
    _messageWindow.hasOlder ||
    _messageWindow.hasNewer ||
    messages.length > DEFERRED_REPLAY_ENTRY_THRESHOLD
  ) {
    return true;
  }

  let textSize = 0;
  for (const message of messages) {
    textSize += String(message?.heading ?? "").length;
    textSize += String(message?.content ?? "").length;
    for (const value of Object.values(message?.kvps || {})) {
      textSize += typeof value === "string" ? value.length : 500;
    }
    if (textSize > DEFERRED_REPLAY_TEXT_THRESHOLD) return true;
  }
  return false;
}

// DOM already painted for a message, keyed by `getMessageCacheKey`. See
// `/js/message-render-cache.js` for why the signature is the whole safety
// property; this module only supplies the per-message render inputs.
const _renderCache = createRenderCache();

/**
 * Capture the reader's expansion state for the element about to be replaced.
 *
 * Rows are re-created whenever their render inputs change, so a manual expand was
 * thrown away on the very next state push: while a turn streamed, the previous
 * answer's group snapped shut (and looked like it refused to open).
 */
function captureExpansionState(element) {
  if (!element || typeof element.closest !== "function") return null;
  const group = element.closest(".process-group");
  const step = element.classList?.contains("process-step") ? element : element.querySelector?.(".process-step");
  const messageBody = element.querySelector?.(".message-body, .message-agent-response");
  const state = {
    group: group ? group.classList.contains("expanded") : null,
    groupComplete: group ? group.hasAttribute("data-group-complete") : null,
    step: step ? step.classList.contains("expanded") : null,
    body: messageBody ? messageBody.classList.contains("expanded") : null,
  };
  return state.group === null && state.step === null && state.body === null ? null : state;
}

function applyExpansionState(element, state) {
  if (!element || !state) return;
  const group = element.closest?.(".process-group");
  if (group && typeof state.group === "boolean" && group.classList.contains("expanded") !== state.group) {
    if (typeof group.__setExpanded === "function") group.__setExpanded(state.group);
    else group.classList.toggle("expanded", state.group);
  }
  const step = element.classList?.contains("process-step") ? element : element.querySelector?.(".process-step");
  if (step && typeof state.step === "boolean" && step.classList.contains("expanded") !== state.step) {
    if (typeof step.__setExpanded === "function") step.__setExpanded(state.step);
    else step.classList.toggle("expanded", state.step);
  }
  const body = element.querySelector?.(".message-body, .message-agent-response");
  if (body && typeof state.body === "boolean") body.classList.toggle("expanded", state.body);
}

/**
 * True for an answer row whose text is final (`finished` never `false`).
 * Step rows carry no `finished` key, and their expansion state is untouched by
 * this gate because it is keyed on `type === "response"`.
 */
function isCompletedAnswerRow(message) {
  if (!message || message.type !== "response") return false;
  return message.kvps?.finished !== false;
}

/**
 * Should a re-render restore the pre-render expansion state for this row?
 *
 * A live answer streams expanded (`finished: false`). The finished push
 * re-renders the same row: `setupCollapsible(..., false)` collapses it and syncs
 * the button, then `applyExpansionState` re-applied the captured mid-stream
 * `expanded: true` with a raw `classList.toggle` that never syncs the button.
 * The answer ended open with the button reading "Show more" while CSS kept it
 * hidden — "Show more" only appeared after a reload.
 *
 * A finished answer therefore keeps the fresh collapsed end state UNLESS the
 * user expanded it by hand while it streamed (a click sets `data-user-expanded`).
 * Steps and user rows are unaffected.
 */
function shouldRestoreExpansion(message, previousElement) {
  if (!isCompletedAnswerRow(message)) return true;
  const previousMessage = previousElement?.querySelector?.(":scope > .message")
    || previousElement;
  return previousMessage?.dataset?.userExpanded === "true";
}

/** Signature for one log item, given the render inputs it does not carry. */
function currentRenderSignature(message) {
  return messageRenderSignature(message, {
    groupKey: _messageProcessGroups.get(message)?.key || "",
    isStep: _messageIsProcessStep.has(message),
    showToolArgs: Boolean(preferencesStore.showToolArgs),
    // `drawMessageAgent` shows a promoted "Reasoning" row only while the turn is
    // live. Without this in the signature, `shouldReuse` kept the rendered step
    // after the turn ended and a multi-thousand-character reasoning block stayed
    // in the finished transcript (measured: 2,106 chars after turn end).
    turnLive: isTurnLive(),
  });
}

function isTurnLive() {
  return document.getElementById("chat-history")?.dataset?.turnActive === "1";
}

async function renderMessageBatch(messages, options = {}) {
  const generation = options.generation ?? _messageRenderGeneration;
  if (generation !== _messageRenderGeneration) return null;
  const history = getChatHistoryEl();
  const context = {
    messages: normalizeMessages(messages),
    history,
    historyEmpty:
      options.forceHistoryEmpty ?? !history?.querySelector(".message-group"),
    isLargeAppend: false,
    cutoff: 0,
    massRender: false,
    windowRebuild: Boolean(options.windowRebuild),
    messageWindow: getMessageWindowContext(),
    scrollerOptions: {
      smooth: true,
      toleranceRem: 4,
      reapplyDelayMs: 1000,
      applyStabilization: true,
    },
    /** @type {Scroller | null} */
    mainScroller: null,
    /** @type {SetMessageResult[]} */
    results: [],
  };

  context.isLargeAppend = !context.historyEmpty && context.messages.length > 10;
  context.cutoff = context.isLargeAppend
    ? Math.max(0, context.messages.length - 2)
    : 0;
  context.massRender =
    Boolean(options.forceMassRender) ||
    context.historyEmpty ||
    context.isLargeAppend;
  context.scrollerOptions.smooth = !context.massRender;

  await callJsExtensions("set_messages_before_loop", context);
  if (generation !== _messageRenderGeneration) {
    context.history?.replaceChildren();
    return null;
  }

  if (context.history) {
    context.mainScroller = new Scroller(
      context.history,
      context.scrollerOptions,
    );
  }

  const previousDeferredHeaders = _deferredGroupHeaders;
  if (context.windowRebuild) _deferredGroupHeaders = new Set();
  try {
    for (let i = 0; i < context.messages.length; i++) {
      if (generation !== _messageRenderGeneration) break;
      const message = context.messages[i];
      const messageKey = getMessageCacheKey(message);
      if (
        options.virtualizeOffscreen &&
        messageKey &&
        !_messageWindow.isKeyVisible(messageKey)
      ) {
        context.results.push({
          args: message,
          result: { element: null, virtualized: true, dontScroll: true },
        });
        continue;
      }
      _massRender =
        Boolean(options.forceMassRender) ||
        context.historyEmpty ||
        (context.isLargeAppend && i < context.cutoff);
      _windowedRender = Boolean(options.windowedRender);
      // Reuse regardless of `massRender`: on a long chat `isLargeAppend` makes
      // massRender true on EVERY batch, so gating on it disabled the cache
      // entirely. A reused element is already fully rendered; only a history with
      // no DOM at all must build from scratch.
      if (
        messageKey &&
        !context.historyEmpty &&
        !options.forceMassRender &&
        _renderCache.shouldReuse(messageKey, currentRenderSignature(message))
      ) {
        const existing = context.history?.querySelector(
          `[data-message-key="${CSS.escape(messageKey)}"]`,
        );
        if (existing) {
          context.results.push({
            args: message,
            result: { element: existing, dontScroll: true, reused: true },
          });
          continue;
        }
        _renderCache.forget(messageKey);
      }
      const previousElement = messageKey
        ? context.history?.querySelector(`[data-message-key="${CSS.escape(messageKey)}"]`)
        : null;
      const finishedAnswer = isCompletedAnswerRow(message);
      // A finished answer keeps the collapsed state setupCollapsible just set,
      // unless the user expanded it by hand while it streamed.
      const expansion = shouldRestoreExpansion(message, previousElement)
        ? captureExpansionState(previousElement)
        : null;
      const entry = await setMessage(message);
      if (generation !== _messageRenderGeneration) {
        context.history?.replaceChildren();
        break;
      }
      if (expansion) {
        const target = entry?.result?.element || entry?.element;
        const answerEl = target?.querySelector?.(".message-agent-response");
        // A deliberate manual expand on an answer row is restored through
        // `__setExpanded` so the button label follows the restored state;
        // `applyExpansionState`'s raw toggle would leave "Show more" on an
        // expanded bubble.
        if (finishedAnswer && typeof answerEl?.__setExpanded === "function") {
          answerEl.__setExpanded(Boolean(expansion.body));
          // The restored element is a fresh node: without re-stamping the
          // intent, the NEXT rebuild of this row collapses it again. Manual
          // intent has to survive more than one rebuild.
          answerEl.dataset.userExpanded = String(Boolean(expansion.body));
        } else {
          applyExpansionState(target, expansion);
        }
      }
      if (messageKey) {
        _renderCache.remember(messageKey, currentRenderSignature(message));
      }
      context.results.push(entry);
    }

    if (generation === _messageRenderGeneration) {
      if (context.windowRebuild) {
        const deferred = _deferredGroupHeaders;
        _deferredGroupHeaders = previousDeferredHeaders;
        deferred.forEach(updateProcessGroupHeader);
      }
      updateMessageWindowIndicators(context.history);
      if (
        context.windowRebuild &&
        typeof preferencesStore.applyCurrentDetailMode === "function"
      ) {
        await preferencesStore.applyCurrentDetailMode(context.history);
      }
      refreshMessageWindowResizeObserver(context.history);
      await callJsExtensions("set_messages_after_loop", context);
    }
  } finally {
    _deferredGroupHeaders = previousDeferredHeaders;
    _massRender = false;
    _windowedRender = false;
  }

  if (generation !== _messageRenderGeneration) return null;

  const lastResult = context.results[context.results.length - 1]?.result;
  const shouldScroll =
    !options.suppressScroll &&
    (context.historyEmpty || !lastResult?.dontScroll);

  // Real position, not the flag: a reader who scrolled up with a wheel has the
  // flag set, but a programmatic offset or a browser restore only moves
  // scrollTop. Both must suppress the follow-tail snap, or the view jumps to the
  // bottom on the next push while the reader is mid-transcript.
  const readerAtTail = () => !isMessageWindowPinnedUp();

  if (shouldScroll && readerAtTail()) context.mainScroller?.reApplyScroll();

  if (_scrollOnNextProcessGroup === "scroll") {
    requestAnimationFrame(() => {
      if (!readerAtTail()) {
        _scrollOnNextProcessGroup = null;
        return;
      }
      if (
        generation !== _messageRenderGeneration ||
        _scrollOnNextProcessGroup !== "scroll"
      ) {
        return;
      }
      context.mainScroller?.scrollToBottom();
      _scrollOnNextProcessGroup = null;
    });
  }

  return context;
}

// entrypoint called from poll/WS communication, this is how all messages are rendered and updated
// input is raw log format
/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {Promise<SetMessageResult>}
 */
export async function setMessage({
  no,
  id,
  type,
  heading,
  content,
  kvps,
  timestamp,
  agentno,
  ...additional
}) {
  const rawMessage = arguments[0];
  // Older turns may have persisted a flat response protocol object verbatim.
  // Decode only a complete, explicitly named response; ordinary JSON stays intact.
  if (type === "response" && typeof content === "string" && content.trim().startsWith("{")) {
    try {
      const envelope = JSON.parse(content);
      if (envelope && !Array.isArray(envelope) && envelope.tool_name === "response" &&
          typeof envelope.text === "string" && envelope.text.trim()) {
        content = envelope.text;
      }
    } catch (_) {
      // Some old models emitted literal newlines inside the JSON string. Only
      // recover an unambiguous final response wrapper, not arbitrary JSON.
      const match = content.match(/^\s*\{\s*"headline"\s*:[\s\S]*?,\s*"text"\s*:\s*"([\s\S]*)"\s*,\s*"tool_name"\s*:\s*"response"\s*\}\s*$/);
      if (match) {
        try {
          content = JSON.parse('"' + match[1].replace(/\n/g, '\\n').replace(/\r/g, '\\r').replace(/\t/g, '\\t') + '"');
        } catch (_) { /* Keep the original if it cannot be decoded safely. */ }
      }
    }
  }
  const handler = await getMessageHandler(type);
  // prefer log ID if set to match user message created on frontend with backend updates
  const handlerArgs = {
    no,
    id: id || String(no) || "",
    type,
    heading,
    content,
    kvps,
    timestamp,
    agentno,
    ...additional,
  };
  handlerArgs[PROCESS_GROUP_RENDER_INFO] = _messageProcessGroups.get(rawMessage);
  // Plugins may rewrite an entry before it is drawn (or drop it entirely).
  if (hasJsExtensions("message_before_render")) {
    const before = { message: rawMessage, args: handlerArgs, cancel: false };
    try {
      await callJsExtensions("message_before_render", before);
    } catch (beforeErr) {
      console.error(`[messages] Error in message_before_render for "${handlerArgs.type}":`, beforeErr);
    }
    if (before.cancel) {
      return { args: rawMessage, result: { element: null } };
    }
  }
  // A meaningful row after the turn's final (failure, safety warning, delayed
  // tool result, plugin output) must stay visible, but not as a new run
  // disclosure or a second status. Render it as its own plain row.
  const handlerResult = _postFinalStandaloneMessages.has(rawMessage)
    ? renderPostFinalMessage(handlerArgs)
    : await handler(handlerArgs);
  const messageKey = getMessageCacheKey(rawMessage);

  if (handlerResult?.element && messageKey) {
    handlerResult.element.dataset.messageKey = messageKey;
  }
  if (handlerResult?.element && no !== undefined && no !== null) {
    handlerResult.element.dataset.logNo = String(no);
  }

  if (handlerResult?.element && hasJsExtensions("message_rendered")) {
    await callJsExtensions("message_rendered", {
      message: rawMessage, type, id: handlerArgs.id, element: handlerResult.element,
    });
  }

  const entryGroup = handlerResult?.element
    ? handlerResult.step?.closest(".process-group") ||
      handlerResult.element.closest(".process-group") ||
      handlerResult.element.querySelector(".process-group")
    : null;
  const entryComplete = entryGroup ? isProcessGroupComplete(entryGroup) : false;

  if (entryGroup && hasJsExtensions("process_group_rendered")) {
    const previous = _pluginGroupCompletion.get(entryGroup);
    _pluginGroupCompletion.set(entryGroup, entryComplete);
    await callJsExtensions("process_group_rendered", {
      group: entryGroup, header: entryGroup.querySelector(".process-group-header"),
      message: rawMessage, complete: entryComplete,
      event: previous === undefined ? "created" : (!previous && entryComplete ? "completed" : "updated"),
    });
  }

  // A dedicated actions row inside the group header for plugin buttons. Kept
  // independent of process_group_rendered so a plugin can use it alone.
  if (entryGroup && hasJsExtensions("process_group_actions")) {
    const header = entryGroup.querySelector(".process-group-header");
    if (header) {
      let actions = header.querySelector(":scope > .process-group-actions");
      if (!actions) {
        actions = document.createElement("div");
        actions.className = "process-group-actions";
        header.appendChild(actions);
      }
      try {
        await callJsExtensions("process_group_actions", {
          group: entryGroup, header, actions, message: rawMessage, complete: entryComplete,
        });
      } catch (actionsErr) {
        console.error("[messages] Error in process_group_actions:", actionsErr);
      }
    }
  }

  if (handlerResult?.step) {
    handlerResult.step.__renderDetail = async () => {
      if (!handlerResult.step?.isConnected) return null;
      return await requestDeferredMessageDetail(rawMessage, handlerResult.step);
    };
    handlerResult.step.__discardDetail = () =>
      discardProcessStepDetail(handlerResult.step);
    handlerResult.step.__setExpanded = (expanded) =>
      toggleStepCollapse(handlerResult.step, expanded);

    if (hasJsExtensions("process_step_rendered")) {
      const stepCtx = {
        message: rawMessage,
        type,
        id: handlerArgs.id,
        step: handlerResult.step,
        header: handlerResult.step.querySelector(".process-step-header"),
        detail: handlerResult.detail || handlerResult.step.querySelector(".process-step-detail"),
        log: rawMessage,
      };
      try {
        await callJsExtensions("process_step_rendered", stepCtx);
      } catch (stepErr) {
        console.error(`[messages] Error in process_step_rendered for "${type}":`, stepErr);
      }
    }
  }

  // Message action buttons contribution slot
  if (handlerResult?.element && hasJsExtensions("get_message_actions")) {
    // SCOPED. An unscoped `.step-action-buttons` matched the copy bar that
    // `adjustMarkdownRender` puts inside a code block / table, so plugin actions
    // (and the seam test button) were appended into the FIRST code block's bar
    // instead of the message's own. Measured: block AAAA owned 4 buttons
    // (copy-code + expand + speak + seam), and the seam button copied
    // `response:<lcm-id>` rather than the block text.
    const actionContainer =
      handlerResult.element.querySelector(":scope > .step-detail-actions") ||
      handlerResult.element.querySelector(":scope > .step-action-buttons") ||
      handlerResult.element.querySelector(":scope > .message-actions") ||
      (handlerResult.element.classList?.contains("step-action-buttons") ? handlerResult.element : null);
    if (actionContainer) {
      const originalSnapshot = Array.isArray(handlerResult.actionButtons)
        ? [...handlerResult.actionButtons]
        : [];
      const actionButtonsMutable = [...originalSnapshot];
      const actionCtx = {
        message: rawMessage,
        type,
        id: handlerArgs.id,
        element: handlerResult.element,
        container: actionContainer,
        actionButtons: actionButtonsMutable,
        createActionButton,
      };
      try {
        await callJsExtensions("get_message_actions", actionCtx);
        const nextActions = actionCtx.actionButtons;
        const modified =
          !Array.isArray(nextActions) ||
          nextActions.length !== originalSnapshot.length ||
          nextActions.some((btn, i) => btn !== originalSnapshot[i]);
        if (Array.isArray(nextActions) && modified) {
          syncActionButtons(actionContainer, nextActions);
          handlerResult.actionButtons = nextActions;
        }
      } catch (actionErr) {
        console.error(`[messages] Error in get_message_actions for "${type}":`, actionErr);
      }
    }
  }

  return {
    args: rawMessage,
    result: handlerResult,
  }
}

function getOrCreateMessageContainer(
  id,
  position,
  containerClasses = [],
  forceNewGroup = false,
) {
  let container = getChatHistoryElementById(`message-${id}`);
  if (!container) {
    container = document.createElement("div");
    container.id = `message-${id}`;
    container.classList.add("message-container");
  }

  if (containerClasses.length) {
    container.classList.add(...containerClasses);
  }

  if (!container.parentNode) {
    appendToMessageGroup(container, position, forceNewGroup);
  }

  return container;
}

function getChatHistoryEl() {
  if (!_chatHistory) _chatHistory = document.getElementById("chat-history");
  return _chatHistory;
}

function getChatHistoryElementById(id) {
  const history = getChatHistoryEl();
  if (!history || !id) return null;
  if (globalThis.CSS?.escape) {
    return history.querySelector(`#${globalThis.CSS.escape(id)}`);
  }
  return Array.from(history.querySelectorAll("[id]")).find(
    (element) => element.id === id,
  ) || null;
}

function getLastMessageGroup() {
  const groups = getChatHistoryEl()?.querySelectorAll(":scope > .message-group");
  return groups?.[groups.length - 1] || null;
}

function getMessageWindowContext() {
  return {
    start: _messageWindow.visibleStart,
    end: _messageWindow.visibleEnd,
    total: _messageWindow.size,
    rendered: _messageWindow.renderedCount,
    older: _messageWindow.olderCount,
    newer: _messageWindow.newerCount,
    hasOlder: _messageWindow.hasOlder,
    hasNewer: _messageWindow.hasNewer,
  };
}

function getProcessGroupPageState(messages) {
  const groups = new Map();
  for (const message of messages) {
    const group = _messageProcessGroups.get(message);
    if (!group) continue;
    let state = groups.get(group.key);
    if (!state) {
      state = { group, steps: [] };
      groups.set(group.key, state);
    }
    if (_messageIsProcessStep.has(message)) state.steps.push(message);
  }
  return groups;
}

function isReplayPageableTerminal(message) {
  const kvps = message?.kvps || {};
  return message?.type === "code_exe" && Number(message.agentno || 0) === 0 &&
    / icon:\/\/done_all$/.test(message.heading || "") &&
    kvps.background == null && kvps.wait == null;
}

function initializeReplayPages(messages, height) {
  if (!height) return;
  const groups = getProcessGroupPageState(messages);
  // Root responses are standalone now; completion comes from the classifier's
  // turn state for the run's turn. A run of a live/current turn is never
  // trimmed as settled history.
  const completed = new Set();
  for (const [key, state] of groups) {
    const turnKey = state.group?.turnKey;
    const turn = turnKey ? _messageTurnInfosByKey.get(turnKey) : null;
    if (turn && !isTurnStatusLive(turn)) completed.add(key);
  }
  const limit = Math.min(PROCESS_GROUP_STEP_PAGE_SIZE, Math.max(8, Math.ceil(height / 60) + 4));
  for (const [key, state] of groups) {
    if (!completed.has(key) || _replayHiddenSteps.has(key)) continue;
    const terminal = state.steps.filter((message) =>
      isReplayPageableTerminal(message) && getMessageCacheKey(message)
    );
    if (terminal.length <= limit) continue;
    _replayHiddenSteps.set(key, new Set(terminal.slice(0, -limit).map(getMessageCacheKey)));
  }
}

function getProcessGroupRenderMessages(messages) {
  const groups = getProcessGroupPageState(messages);
  _renderedProcessGroupPages = new Map();
  const hiddenMessages = new Set();
  for (const [key, state] of groups) {
    const replayHidden = _replayHiddenSteps.get(key);
    const limit = _processGroupStepLimits.get(key) || PROCESS_GROUP_STEP_PAGE_SIZE;
    const legacyHidden = Math.max(0, state.steps.length - limit);
    const hiddenSteps = state.steps.filter((message, index) => {
      if (replayHidden) {
        const key = getMessageCacheKey(message);
        if (!isReplayPageableTerminal(message)) replayHidden.delete(key);
        return replayHidden.has(key);
      }
      // Explicit status records and potentially running terminal steps remain visible.
      return index < legacyHidden && index < state.steps.length - 1 &&
        !['warning', 'error', 'rate_limit', 'response'].includes(message.type) &&
        (message.type !== 'code_exe' || isReplayPageableTerminal(message));
    });
    hiddenSteps.forEach((message) => hiddenMessages.add(message));
    _renderedProcessGroupPages.set(key, {
      ...state, hiddenSteps, hidden: hiddenSteps.length,
      visible: state.steps.length - hiddenSteps.length,
    });
  }
  return messages.filter((message) =>
    !hiddenMessages.has(message) &&
    !_postFinalHousekeepingKeys.has(getMessageCacheKey(message))
  );
}

function hasOutOfOrderRender(messages, history) {
  if (!history || !Array.isArray(messages) || !messages.length) return false;
  const renderedNos = [...history.querySelectorAll("[data-log-no]")]
    .map((element) => Number(element.dataset.logNo))
    .filter((value) => Number.isFinite(value));
  if (!renderedNos.length) return false;
  const newestRendered = Math.max(...renderedNos);
  const renderedKeys = new Set(
    [...history.querySelectorAll("[data-message-key]")].map(
      (element) => element.dataset.messageKey,
    ),
  );
  return messages.some((message) => {
    const no = Number(message?.no);
    if (!Number.isFinite(no) || no >= newestRendered) return false;
    const key = getMessageCacheKey(message);
    // Virtualized rows are deliberately absent from the DOM.
    if (!key || !_messageWindow.isKeyVisible(key)) return false;
    return !renderedKeys.has(key);
  });
}

function hasCappedProcessGroupUpdate(messages, windowMessages, addedMessageKeys) {
  if (!messages.length) return false;
  const groupStates = getProcessGroupPageState(windowMessages);
  return messages.some((message) => {
    const group = _messageProcessGroups.get(message);
    if (!group || !_messageIsProcessStep.has(message)) return false;
    const total = groupStates.get(group.key)?.steps.length || 0;
    const limit = _processGroupStepLimits.get(group.key) ||
      PROCESS_GROUP_STEP_PAGE_SIZE;
    return total > limit && addedMessageKeys.has(getMessageCacheKey(message));
  });
}

function applyProcessGroupSummary(group, state) {
  const groupState = state?.group;
  if (!groupState) return;
  // A run is complete once a root response or a finished record closed it, and
  // any run that does not belong to the newest turn is settled history. This is
  // classifier metadata over the FULL log, so replay/paging cannot reopen it.
  if (groupState.turnKey) {
    const isCurrentTurn = groupState.turnKey === _messageCurrentTurnKey;
    group.dataset.turnCurrent = isCurrentTurn ? "1" : "0";
  }
  // Closed stays closed; a post-turn info step must not re-open a run.
  group.classList.toggle("trailing-only", Boolean(groupState.trailingOnly));
  group.classList.toggle("empty-run", Boolean(groupState.emptyRun));
  if (groupState.complete && !group.hasAttribute("data-group-complete")) {
    group.setAttribute("data-group-complete", "true");
    group
      .querySelectorAll(".step-title.shiny-text")
      .forEach((element) => element.classList.remove("shiny-text"));
  }
  updateProcessGroupHeader(group);
}

function updateProcessGroupSummaries(history) {
  history?.querySelectorAll(".process-group[data-render-group-key]").forEach((group) => {
    const state = _renderedProcessGroupPages.get(group.dataset.renderGroupKey);
    if (state) applyProcessGroupSummary(group, state);
  });
}

function updateProcessGroupPagingControls(history) {
  const groupsByKey = new Map();
  history
    ?.querySelectorAll(".process-group[data-render-group-key]")
    .forEach((group) => groupsByKey.set(group.dataset.renderGroupKey, group));

  // Drop page buttons for groups that are no longer capped or no longer mounted.
  history?.querySelectorAll(".process-group-show-more").forEach((element) => {
    const key = element.closest(".process-group")?.dataset?.renderGroupKey;
    const state = key ? _renderedProcessGroupPages.get(key) : null;
    if (!state || state.hidden <= 0 || !groupsByKey.get(key)) element.remove();
  });

  for (const [key, state] of _renderedProcessGroupPages) {
    const group = groupsByKey.get(key);
    if (!group) continue;

    // This runs on every streamed push of a long turn. Rebuilding the header,
    // removing steps and recreating the button when the visible slice has not
    // changed is what made long sequences feel janky; the visible keys are the
    // only thing the refresh actually renders.
    applyProcessGroupSummary(group, state);
    const signature = state.steps
      .map((message) => `${getMessageCacheKey(message) || ""}:${message.timestamp ?? ""}`)
      .join("|") + `;hidden:${state.hiddenSteps.map(getMessageCacheKey).join('|')}`;
    if (group.dataset.pagingSignature === signature) continue;

    const allSteps = state.steps;
    const firstTimestamp = allSteps[0]?.timestamp;
    const lastTimestamp = allSteps.at(-1)?.timestamp;
    if (firstTimestamp != null) {
      group.dataset.fullStartTimestamp = String(firstTimestamp);
      group.setAttribute("data-start-timestamp", String(firstTimestamp));
    }
    if (lastTimestamp != null) {
      group.dataset.fullEndTimestamp = String(lastTimestamp);
    }
    group.dataset.fullAgentSteps = String(
      Math.max(
        0,
        allSteps.filter((message) => message?.type === "agent").length,
      ),
    );
    group.dataset.fullWarningSteps = String(
      allSteps.filter((message) => message?.type === "warning").length,
    );
    group.dataset.fullInfoSteps = String(
      allSteps.filter((message) => message?.type === "info").length,
    );
    updateProcessGroupHeader(group);

    if (state.hidden <= 0) {
      group.dataset.pagingSignature = signature;
      continue;
    }

    // The paging filter only decides what to RENDER, so a step that falls behind
    // the cap after being drawn stays in the DOM unless it is removed here. The
    // old full-window rebuild dropped it implicitly; the incremental batch path
    // does not, which left a capped group showing every step while still
    // offering "Show more".
    const hiddenKeys = new Set(
      state.hiddenSteps
        .map((message) => getMessageCacheKey(message))
        .filter(Boolean),
    );
    if (hiddenKeys.size) {
      // `#chat-history` uses native scroll anchoring, so the browser adjusts the
      // offset for removed height above the reader. Subtracting the removed
      // height here as well moved the view a second time, the opposite way.
      group
        .querySelectorAll(".process-step[data-message-key]")
        .forEach((element) => {
          if (!hiddenKeys.has(element.dataset.messageKey)) return;
          element.remove();
        });
    }

    const stepsContainer = group.querySelector(":scope .process-steps");
    if (!stepsContainer) continue;
    // The pager lives OUTSIDE the collapsible content. A long run is capped even
    // while the disclosure is collapsed, and collapsed content is `inert`, so a
    // pager inside it would be unreachable exactly when it is needed.
    let button = group.querySelector(
      ":scope > .process-group-show-more",
    );
    if (!button) {
      button = document.createElement("button");
      button.type = "button";
      button.className = "process-group-show-more";
      button.addEventListener("click", () => {
        void showMoreProcessGroupSteps(key);
      });
      group.insertBefore(button, stepsContainer.parentElement);
    }
    button.textContent = _replayHiddenSteps.has(key) ? "Show earlier steps" : "Show more";
    const nextCount = Math.min(PROCESS_GROUP_STEP_PAGE_SIZE, state.hidden);
    button.setAttribute("aria-label", `Show ${nextCount} earlier steps`);
    group.dataset.pagingSignature = signature;
  }
}

function showMoreProcessGroupSteps(groupKey) {
  const generation = _messageRenderGeneration;
  const task = _messageRenderQueue.then(async () => {
    if (generation !== _messageRenderGeneration) return false;
    const replayHidden = _replayHiddenSteps.get(groupKey);
    const state = _renderedProcessGroupPages.get(groupKey);
    const reveal = (state?.hiddenSteps || []).slice(-PROCESS_GROUP_STEP_PAGE_SIZE);
    const active = document.activeElement;
    const restoreFocus = active?.classList.contains("process-group-show-more") &&
      active.closest(".process-group")?.dataset.renderGroupKey === groupKey;
    if (replayHidden) {
      // Disclosure navigates earlier content; later resize callbacks must not
      // pull the reader back to the tail after the anchor-preserving rebuild.
      _messageWindowPinnedUp = true;
      _messageWindowFollowTail = false;
      cancelPendingScroll(getChatHistoryEl());
      for (const message of reveal) {
        replayHidden.delete(getMessageCacheKey(message));
      }
    } else {
      const current = _processGroupStepLimits.get(groupKey) || PROCESS_GROUP_STEP_PAGE_SIZE;
      _processGroupStepLimits.set(groupKey, current + PROCESS_GROUP_STEP_PAGE_SIZE);
    }
    const rendered = await renderMessageWindow({ preserveScroll: true, generation });
    if (rendered && restoreFocus && generation === _messageRenderGeneration &&
        document.activeElement === document.body) {
      const group = [...(getChatHistoryEl()?.querySelectorAll(".process-group[data-render-group-key]") || [])]
        .find((element) => element.dataset.renderGroupKey === groupKey);
      const control = group?.querySelector(".process-group-show-more");
      const firstKey = getMessageCacheKey(reveal[0]);
      const firstStep = firstKey && [...(group?.querySelectorAll(".process-step[data-message-key]") || [])]
        .find((element) => element.dataset.messageKey === firstKey);
      const target = control || firstStep;
      if (target) {
        if (!control) target.setAttribute("tabindex", "-1");
        target.focus({ preventScroll: true });
      }
    }
    return true;
  });
  _messageRenderQueue = task.catch(() => undefined);
  return task;
}

function shouldFollowMessageTail() {
  if (_messageWindow.size === 0) return true;
  if (_messageWindowPinnedUp) return false;
  if (!_messageWindowFollowTail) return false;
  // `_messageWindow.isAtTail()` is RECORD BOUNDS, not pixels: with every row
  // loaded it stays true however far up the reader scrolled, so a push treated a
  // reader parked mid-transcript as "following" and re-pinned them to the bottom
  // (the reported jump right after sending). Pixels decide what to follow.
  const history = getChatHistoryEl();
  if (history) {
    const gap = history.scrollHeight - history.scrollTop - history.clientHeight;
    if (gap > MESSAGE_WINDOW_TAIL_TOLERANCE_PX) return false;
  }
  return _messageWindow.isAtTail();
}

async function renderDeferredMessageDetail(message) {
  const entry = await setMessage(message);
  await callJsExtensions("set_messages_after_loop", {
    messages: [message],
    history: getChatHistoryEl(),
    historyEmpty: true,
    isLargeAppend: false,
    cutoff: 0,
    massRender: false,
    windowRebuild: false,
    detailMaterialization: true,
    messageWindow: getMessageWindowContext(),
    mainScroller: null,
    results: [entry],
  });
  return entry;
}

function requestDeferredMessageDetail(message, step) {
  const staging = _chatHistory?.classList?.contains("message-window-staging") ? _chatHistory : null;
  if (staging?.contains(step)) {
    return renderDeferredMessageDetail(message);
  }

  const generation = _messageRenderGeneration;
  const task = _messageRenderQueue.then(async () => {
    if (generation !== _messageRenderGeneration || !step?.isConnected) return null;
    return await renderDeferredMessageDetail(message);
  });
  _messageRenderQueue = task.catch(() => undefined);
  return task;
}

function bindMessageWindow(history) {
  if (!history || _messageWindowHistory === history) return;
  _messageWindowHistory = history;
  _lastMessageWindowScrollTop = history.scrollTop;

  const noteUserScrollIntent = () => {
    _messageWindowIntentEpoch++;
    _messageWindowUserScrollUntil =
      messageWindowNow() + MESSAGE_WINDOW_USER_SCROLL_GRACE_MS;
  };

  history.addEventListener(
    "wheel",
    (event) => {
      noteUserScrollIntent();
      if (Number(event.deltaY) < 0) {
        _messageWindowPinnedUp = true;
        // A page that exactly fills the viewport never moves scrollTop when it
        // is already at the top, so no scroll event asks for the next page.
        // Load at the edge on the wheel itself, still through the queued path.
        if (
          history.scrollTop <= MESSAGE_WINDOW_BOUNDARY_TOLERANCE_PX &&
          (_messageWindow.hasOlder || _olderLogPagerAvailable) &&
          !_messageWindowRenderPromise &&
          !_messageWindowLoadingDirection &&
          !_messageWindowSuppressScrollEvents
        ) {
          void shiftMessageWindow("older");
        }
      } else if (
        Number(event.deltaY) > 0 &&
        history.scrollHeight - history.scrollTop - history.clientHeight <=
          MESSAGE_WINDOW_TAIL_TOLERANCE_PX
      ) {
        _messageWindowPinnedUp = false;
      }
    },
    { passive: true },
  );
  history.addEventListener("touchstart", noteUserScrollIntent, {
    passive: true,
  });
  history.addEventListener("pointerdown", () => {
    _messageWindowPointerActive = true;
    noteUserScrollIntent();
  });
  globalThis.addEventListener("pointerup", () => {
    _messageWindowPointerActive = false;
  });
  globalThis.addEventListener("pointercancel", () => {
    _messageWindowPointerActive = false;
  });
  globalThis.addEventListener("keydown", (event) => {
    const target = event.target;
    if (
      target instanceof Element &&
      target.closest("input, textarea, select, [contenteditable='true']")
    ) {
      return;
    }
    if (
      ["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End"].includes(
        event.key,
      )
    ) {
      noteUserScrollIntent();
      if (["ArrowUp", "PageUp", "Home"].includes(event.key)) {
        _messageWindowPinnedUp = true;
      } else if (
        history.scrollHeight - history.scrollTop - history.clientHeight <=
        MESSAGE_WINDOW_TAIL_TOLERANCE_PX
      ) {
        _messageWindowPinnedUp = false;
      }
    }
  });

  history.addEventListener(
    "scroll",
    () => {
      if (_messageWindowScrollFrame != null) return;
      _messageWindowScrollFrame = requestAnimationFrame(() => {
        _messageWindowScrollFrame = null;
        if (_messageWindowRenderPromise) return;

        const previous = _lastMessageWindowScrollTop;
        const current = history.scrollTop;
        const direction = current < previous ? "older" : current > previous ? "newer" : null;
        _lastMessageWindowScrollTop = current;

        const hasUserScrollIntent =
          _messageWindowPointerActive ||
          messageWindowNow() <= _messageWindowUserScrollUntil;
        const bottomDistance =
          history.scrollHeight - current - history.clientHeight;

        if (hasUserScrollIntent && direction) {
          if (direction === "older") _messageWindowPinnedUp = true;
          if (
            direction === "newer" &&
            bottomDistance <= MESSAGE_WINDOW_TAIL_TOLERANCE_PX
          ) {
            _messageWindowPinnedUp = false;
          }
          _messageWindowFollowTail =
            _messageWindow.isAtTail() &&
            bottomDistance <= MESSAGE_WINDOW_TAIL_TOLERANCE_PX;
        }

        if (
          _messageWindowSuppressScrollEvents ||
          _messageWindowRenderPromise ||
          !hasUserScrollIntent
        ) {
          return;
        }

        if (
          direction === "older" &&
          current <= MESSAGE_WINDOW_BOUNDARY_TOLERANCE_PX &&
          (_messageWindow.hasOlder || _olderLogPagerAvailable)
        ) {
          void shiftMessageWindow("older");
          return;
        }

        if (
          direction === "newer" &&
          bottomDistance <= MESSAGE_WINDOW_BOUNDARY_TOLERANCE_PX &&
          _messageWindow.hasNewer
        ) {
          void shiftMessageWindow("newer");
        }
      });
    },
    { passive: true },
  );
}

function messageWindowNow() {
  return globalThis.performance?.now?.() ?? Date.now();
}

function refreshMessageWindowResizeObserver(history) {
  if (!history || typeof ResizeObserver === "undefined") return;
  if (!_messageWindowResizeObserver) {
    _messageWindowResizeObserver = new ResizeObserver((entries) => {
      entries.forEach((entry) =>
        refreshCollapsibleMessageOverflow(entry.target),
      );

      const liveHistory = getChatHistoryEl();
      if (liveHistory) scheduleWindowFill(liveHistory, _messageRenderGeneration);
      if (
        _messageWindowSuppressScrollEvents ||
        _messageWindowRenderPromise ||
        _messageWindowPinnedUp ||
        !_messageWindowFollowTail ||
        !_messageWindow.isAtTail()
      ) {
        return;
      }

      cancelPendingScroll(liveHistory);
      liveHistory.scrollTop = liveHistory.scrollHeight;
      _lastMessageWindowScrollTop = liveHistory.scrollTop;
    });
  }

  history
    .querySelectorAll(":scope > .message-group")
    .forEach((group) => _messageWindowResizeObserver.observe(group));
}

let _olderLogLoader = null;
// The window model only knows the items it was handed, so a server-windowed
// payload (log_start > 0) looks like the head of history: hasOlder is false and
// older pages became unreachable after a reload. Track the server cursor too.
let _olderLogPagerAvailable = false;

function getTurnInfoForKey(key) {
  if (!key) return null;
  return _messageTurnInfosByKey.get(String(key)) || null;
}

function getTurnInfoForMessage(message) {
  if (!message) return null;
  return getTurnInfoForKey(getMessageCacheKey(message));
}

function turnStatusStartMs(turn) {
  const raw = turn?.start;
  if (raw === undefined || raw === null || raw === "") return null;
  const value = timeToMs(raw);
  return Number.isFinite(value) && value > 0 ? value : null;
}

function turnStatusEndMs(turn) {
  const raw = turn?.end;
  if (raw === undefined || raw === null || raw === "") return null;
  const value = timeToMs(raw);
  return Number.isFinite(value) && value > 0 ? value : null;
}

function formatTurnElapsed(durationMs) {
  const total = Math.max(0, Math.floor(durationMs / 1000));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  const pad = (value) => String(value).padStart(2, "0");
  return hours
    ? `${hours}:${pad(minutes)}:${pad(seconds)}`
    : `${minutes}:${pad(seconds)}`;
}

function isTurnStatusLive(turn) {
  if (!turn?.current || turn.stopped) return false;
  // `turn_active` is the single authoritative liveness flag; a `finished: false`
  // row can survive a lost completion push and would leave a clock ticking
  // forever with no live turn. The snapshot publishes this flag before rows are
  // drawn, so a live turn always has it by the time its user row renders.
  return getChatHistoryEl()?.dataset?.turnActive === "1";
}

function resolveTurnStatusState(turn) {
  // Only an explicit Stop overrides a live authoritative turn.
  if (turn?.stopped) return "stopped";
  if (isTurnStatusLive(turn)) return "running";
  if (turn?.completed) return "completed";
  return "ended";
}

function stopTurnStatusTicker() {
  if (_turnStatusTicker === null) return;
  clearInterval(_turnStatusTicker);
  _turnStatusTicker = null;
}

function ensureTurnStatusTicker() {
  if (_turnStatusTicker !== null) return;
  _turnStatusTicker = setInterval(() => {
    const history = getChatHistoryEl();
    if (!history) {
      stopTurnStatusTicker();
      return;
    }
    if (history.dataset.turnActive !== "1") {
      // The turn ended between pushes: settle from the cached summary once, then
      // stop. A missed transition can never leave a permanently ticking clock.
      updateTurnStatuses(history);
      stopTurnStatusTicker();
      return;
    }
    let anyRunning = false;
    history
      .querySelectorAll('.turn-status[data-turn-state="running"]')
      .forEach((statusEl) => {
        anyRunning = true;
        const startMs = Number(statusEl.dataset.turnStart);
        const elapsedEl = statusEl.querySelector(".turn-status-elapsed");
        if (!elapsedEl || !Number.isFinite(startMs)) return;
        elapsedEl.textContent = formatTurnElapsed(Date.now() - startMs);
      });
    if (!anyRunning) stopTurnStatusTicker();
  }, TURN_STATUS_TICK_MS);
  // A background tab must not keep the event loop alive for a UI clock.
  _turnStatusTicker?.unref?.();
}

function createTurnStatus(turn) {
  const statusEl = document.createElement("div");
  // Reuse the original process-group header grammar (title + metric row) so the
  // single turn status keeps the established visual identity; it is not a
  // disclosure and carries no run chrome.
  statusEl.className = "turn-status process-group-header";
  statusEl.setAttribute("role", "status");
  statusEl.setAttribute("aria-live", "polite");

  const label = document.createElement("span");
  label.className = "group-title turn-status-label";
  statusEl.appendChild(label);

  const metrics = document.createElement("span");
  metrics.className = "group-metrics";
  metrics.innerHTML = `
    <span class="metric-time" title="Start time"><x-icon name="schedule"></x-icon><span class="metric-value turn-status-start">--:--</span></span>
    <span class="metric-steps" title="Steps"><x-icon name="footprint"></x-icon><span class="metric-value turn-status-count">0</span></span>
    <span class="metric-notifications" title="Warnings/Info/Hint" hidden><x-icon name="priority_high"></x-icon><span class="metric-value turn-status-notifications">0</span></span>
    <span class="metric-duration" title="Elapsed"><x-icon name="timer"></x-icon><span class="metric-value turn-status-elapsed">0:00</span></span>
  `;
  statusEl.appendChild(metrics);

  const elapsed = metrics.querySelector(".turn-status-elapsed");
  // The 1 Hz clock must never be announced; only state changes are live.
  elapsed?.setAttribute("aria-live", "off");

  if (turn?.key) statusEl.dataset.turnKey = String(turn.key);
  return statusEl;
}

function formatTurnClock(startMs) {
  if (startMs === null) return "--:--";
  const date = new Date(startMs);
  if (Number.isNaN(date.getTime())) return "--:--";
  const hour12 = getUserHour12();
  const timeZone = getUserTimezone();
  return new Intl.DateTimeFormat(undefined, {
    hour: hour12 ? "numeric" : "2-digit",
    minute: "2-digit",
    hour12,
    timeZone,
  }).format(date);
}

function applyTurnStatus(statusEl, turn) {
  if (!statusEl) return;
  if (turn?.key) statusEl.dataset.turnKey = String(turn.key);
  const state = resolveTurnStatusState(turn);
  const live = state === "running";
  const startMs = turnStatusStartMs(turn);
  const endMs = live ? null : turnStatusEndMs(turn);
  const endedMs =
    endMs ?? (live ? null : turnStatusStartMs({ start: turn?.last }));
  const elapsedMs =
    startMs !== null
      ? Math.max(0, (endedMs ?? (live ? Date.now() : startMs)) - startMs)
      : null;

  if (statusEl.dataset.turnState !== state) {
    statusEl.dataset.turnState = state;
  }
  const labelEl = statusEl.querySelector(".turn-status-label");
  if (labelEl && labelEl.textContent !== TURN_STATUS_LABELS[state]) {
    labelEl.textContent = TURN_STATUS_LABELS[state];
  }

  const startEl = statusEl.querySelector(".turn-status-start");
  if (startEl) {
    const timeKey = `${startMs ?? ""}:${getUserHour12()}:${getUserTimezone()}`;
    if (startEl.dataset.timeKey !== timeKey) {
      startEl.dataset.timeKey = timeKey;
      startEl.textContent = formatTurnClock(startMs);
    }
  }

  const countEl = statusEl.querySelector(".turn-status-count");
  if (countEl) {
    if (turn.partial && !turn.serverExact) {
      // The cache has a hole (a page gap), so an exact count is unknowable.
      // Never present a partial number as the whole-turn count.
      if (countEl.textContent !== "…") countEl.textContent = "…";
      delete statusEl.dataset.turnSteps;
      delete countEl.dataset.turnSteps;
    } else {
      const steps = Math.max(0, Number(turn.steps) || 0);
      const text = String(steps);
      if (countEl.textContent !== text) countEl.textContent = text;
      statusEl.dataset.turnSteps = String(steps);
      countEl.dataset.turnSteps = String(steps);
    }
  }

  const notificationsEl = statusEl.querySelector(".metric-notifications");
  if (notificationsEl) {
    const warnings = Math.max(0, Number(turn.warningCount) || 0);
    const infos = Math.max(0, Number(turn.infoCount) || 0);
    const total = warnings + infos;
    const valueEl = notificationsEl.querySelector(".turn-status-notifications");
    notificationsEl.classList.remove("status-wrn", "status-inf");
    if (valueEl) valueEl.textContent = String(total);
    notificationsEl.hidden = total <= 0;
    if (total > 0) {
      if (warnings > 0) notificationsEl.classList.add("status-wrn");
      else notificationsEl.classList.add("status-inf");
      notificationsEl.title = `Warnings: ${warnings}, Info: ${infos}`;
    }
  }

  const elapsedEl = statusEl.querySelector(".turn-status-elapsed");
  if (elapsedEl) {
    elapsedEl.textContent = elapsedMs === null ? "" : formatTurnElapsed(elapsedMs);
    elapsedEl.hidden = elapsedMs === null;
  }
  const durationEl = statusEl.querySelector(".metric-duration");
  durationEl?.classList.toggle("display-none", elapsedMs === null);
  const startAttr = startMs === null ? "" : String(Math.round(startMs));
  const endAttr = live || endedMs === null ? "" : String(Math.round(endedMs));
  statusEl.dataset.turnStart = startAttr;
  statusEl.dataset.turnEnd = endAttr;
  if (elapsedEl) {
    elapsedEl.dataset.turnStart = startAttr;
    elapsedEl.dataset.turnEnd = endAttr;
  }
  if (live) ensureTurnStatusTicker();
}

function renderTurnStatus(container, turn) {
  if (!container || !turn) return null;
  const statuses = container.querySelectorAll(":scope > .turn-status");
  statuses.forEach((element, index) => {
    if (index > 0) element.remove();
  });
  let statusEl = statuses[0] || null;
  if (!statusEl) {
    statusEl = createTurnStatus(turn);
    container.appendChild(statusEl);
  }
  applyTurnStatus(statusEl, turn);
  return statusEl;
}

/**
 * Reconcile every mounted user row with its whole-turn summary. Runs after each
 * batch/paging swap and on the turn-end transition, so a reused user row (the
 * window cache skips re-rendering unchanged rows) still gets its status.
 */
function updateTurnStatuses(history = getChatHistoryEl()) {
  if (!history) return;
  history
    .querySelectorAll(".message-container.user-container[data-message-key]")
    .forEach((container) => {
      const turn = getTurnInfoForKey(container.dataset.messageKey);
      if (!turn) return;
      renderTurnStatus(container, turn);
    });
}

/** Wire a server-side pager for older log items (set by index.js). */
export function setOlderLogLoader(loader) {
  _olderLogLoader = typeof loader === "function" ? loader : null;
}

/** Tell the window whether older items still exist on the server. */
export function setOlderLogAvailability(available) {
  const next = !!available;
  if (next === _olderLogPagerAvailable) return;
  _olderLogPagerAvailable = next;
  // Snapshots apply their messages before the cursor is known, so the render
  // that created the window already ran: refresh the boundary indicator here
  // instead of waiting for the next message.
  updateMessageWindowIndicators(getChatHistoryEl());
}

function initialTailCount(history) {
  const height = history?.clientHeight || 0;
  if (height < 1) return _messageWindow.initialLimit;
  return Math.min(_messageWindow.initialLimit, Math.max(8, Math.ceil(height / 60) + 4));
}

/**
 * Load older pages until the transcript fills the viewport, at the boundary, or
 * the server has nothing more. This is the reload case: a short snapshot can
 * leave the reader with no scrollbar at all, so no scroll event will ever ask
 * for the next page. Bounded by a no-progress counter so an overlapping server
 * cursor cannot spin, and every load goes through the queued window rebuild so
 * the visible anchor is preserved through active pushes.
 */
function scheduleWindowFill(history, generation) {
  requestAnimationFrame(() => {
    if (!history || generation !== _messageRenderGeneration) return;
    if (!history.clientHeight) return;
    if (history.scrollHeight > history.clientHeight + 8) {
      _windowFillState = { size: -1, visibleStart: -1, attempts: 0 };
      return;
    }
    if (!_messageWindow.hasOlder && !_olderLogPagerAvailable) {
      _windowFillState = { size: -1, visibleStart: -1, attempts: 0 };
      return;
    }
    if (_messageWindowLoadingDirection || _messageWindowRenderPromise) return;
    const size = _messageWindow.size;
    const visibleStart = _messageWindow.visibleStart;
    if (
      _windowFillState.size === size &&
      _windowFillState.visibleStart === visibleStart
    ) {
      _windowFillState.attempts += 1;
      if (_windowFillState.attempts > 2) return;
    } else {
      _windowFillState = { size, visibleStart, attempts: 0 };
    }
    void loadAdjacentMessageWindow("older");
  });
}

function scheduleTailFill(history, generation, intentEpoch) {
  requestAnimationFrame(() => {
    const task = _messageRenderQueue.then(async () => {
      if (generation !== _messageRenderGeneration || intentEpoch !== _messageWindowIntentEpoch ||
          !_messageWindowFollowTail || !_messageWindow.isAtTail() || !history?.clientHeight ||
          !_messageWindow.hasOlder || _messageWindow.baseRenderedCount >= _messageWindow.initialLimit) return;
      // A mounted replay disclosure already fills the viewport; leave older raw
      // history to the ordinary boundary pager rather than adding overscan.
      if (history.scrollHeight > history.clientHeight &&
          [..._renderedProcessGroupPages].some(([key, state]) =>
            state.hidden > 0 && _replayHiddenSteps.has(key) &&
            history.querySelector(`.process-group[data-render-group-key="${CSS.escape(key)}"] .process-group-show-more`)
          )) return;
      const first = history.querySelector(':scope > .message-group');
      if (!first || first.getBoundingClientRect().top <=
          history.getBoundingClientRect().top - history.clientHeight * 0.25) return;
      const priorStart = _messageWindow.start;
      const priorVisibleStart = _messageWindow.visibleStart;
      _messageWindow.start = Math.max(0, _messageWindow.end - _messageWindow.initialLimit);
      const prefixCount = priorVisibleStart - _messageWindow.visibleStart;
      if (prefixCount <= 0) {
        _messageWindow.start = priorStart;
        return;
      }
      const allMessages = _messageWindow.visibleMessages();
      const prefixKeys = new Set(allMessages.slice(0, prefixCount));
      const prefix = getProcessGroupRenderMessages(allMessages).filter((message) => prefixKeys.has(message));
      const stage = createMessageWindowStagingHistory(history);
      let committed = false;
      _messageWindowSuppressScrollEvents = true;
      _chatHistory = stage;
      try {
        const result = await renderMessageBatch(prefix, {
          forceHistoryEmpty: true,
          forceMassRender: true,
          suppressScroll: true,
          windowedRender: shouldDeferReplayDetails(prefix),
          windowRebuild: true,
          generation,
        });
        if (!result || generation !== _messageRenderGeneration || intentEpoch !== _messageWindowIntentEpoch) return;
        updateProcessGroupPagingControls(stage);
        const anchor = captureMessageWindowAnchor(history);
        const oldHeight = history.scrollHeight;
        const oldTop = history.scrollTop;
        const firstGroup = history.querySelector(':scope > .message-group');
        const token = ++_messageWindowAnchorGuardToken;
        history.style.overflowAnchor = 'none';
        if (_messageWindowAnchorGuardFrame) cancelAnimationFrame(_messageWindowAnchorGuardFrame);
        for (const node of [...stage.querySelectorAll(':scope > .message-group')]) {
          history.insertBefore(node, firstGroup);
        }
        if (!anchor || !restoreMessageWindowAnchor(history, anchor)) {
          history.scrollTop = oldTop + history.scrollHeight - oldHeight;
        }
        committed = true;
        updateMessageWindowIndicators(history);
        refreshCollapsibleMessageOverflow(history);
        _messageWindowResizeObserver?.disconnect();
        refreshMessageWindowResizeObserver(history);
        _messageWindowAnchorGuardFrame = requestAnimationFrame(() => {
          _messageWindowAnchorGuardFrame = 0;
          if (token === _messageWindowAnchorGuardToken) history.style.overflowAnchor = '';
        });
      } finally {
        if (!committed && generation === _messageRenderGeneration) {
          _messageWindow.start = priorStart;
          getProcessGroupRenderMessages(_messageWindow.visibleMessages());
          _renderCache.clear();
        }
        stage.remove();
        if (_chatHistory === stage) _chatHistory = history;
        if (generation === _messageRenderGeneration) _messageWindowSuppressScrollEvents = false;
        if (generation === _messageRenderGeneration && !committed) {
          _messageWindowResizeObserver?.disconnect();
          refreshMessageWindowResizeObserver(history);
        }
      }
    });
    _messageRenderQueue = task.catch(() => undefined);
  });
}

async function shiftMessageWindow(direction) {
  await loadAdjacentMessageWindow(direction);
}

export function loadAdjacentMessageWindow(direction) {
  if (!["older", "newer"].includes(direction)) {
    return Promise.resolve(false);
  }
  if (_messageWindowLoadingDirection) return Promise.resolve(false);

  const generation = _messageRenderGeneration;
  _messageWindowLoadingDirection = direction;
  setMessageWindowIndicatorLoading(getChatHistoryEl(), direction, true);

  const enqueue = (fn) => {
    const queued = _messageRenderQueue.then(fn);
    _messageRenderQueue = queued.catch(() => undefined);
    return queued;
  };

  const task = (async () => {
    try {
      const shifted = await enqueue(() => {
        if (generation !== _messageRenderGeneration) return false;
        return direction === "older"
          ? _messageWindow.shiftOlder()
          : _messageWindow.shiftNewer();
      });
      let moved = shifted;
      if (!moved && direction === "older" && _olderLogLoader) {
        // Everything loaded is already on screen. The HTTP page fetch runs
        // OUTSIDE the render queue: a context switch must not leave the new
        // transcript waiting for the old chat's network request. The loader
        // re-validates context/guid/epoch itself and merges through the queue;
        // the generation check here rejects its result for a detached window.
        const loaded = await _olderLogLoader();
        if (generation !== _messageRenderGeneration) return false;
        if (!loaded) return false;
        moved = await enqueue(() => {
          if (generation !== _messageRenderGeneration) return false;
          return _messageWindow.shiftOlder();
        });
      }
      if (!moved) return false;
      const rendered = await enqueue(async () => {
        if (generation !== _messageRenderGeneration) return false;
        await renderMessageWindow({
          preserveScroll: true,
          prepend: direction === "older",
          generation,
        });
        return generation === _messageRenderGeneration;
      });
      return rendered;
    } finally {
      if (generation === _messageRenderGeneration && _messageWindowLoadingDirection === direction) {
        _messageWindowLoadingDirection = null;
        setMessageWindowIndicatorLoading(getChatHistoryEl(), direction, false);
      }
    }
  })();
  return task;
}

export function scrollMessageWindowToEdge(edge) {
  const generation = _messageRenderGeneration;
  const task = _messageRenderQueue.then(async () => {
    if (generation !== _messageRenderGeneration) return false;
    const history = getChatHistoryEl();

    if (edge === "start") {
      _messageWindowPinnedUp = true;
      _messageWindowFollowTail = false;
      cancelPendingScroll(history);
      if (!_messageWindow.hasOlder && _messageWindow.start === 0) {
        history?.scrollTo({ top: 0, behavior: "instant" });
        return true;
      }
      const priorStart = _messageWindow.start;
      const priorEnd = _messageWindow.end;
      const intentEpoch = _messageWindowIntentEpoch;
      _messageWindow.showHead();
      const rendered = await renderMessageWindow({ preserveScroll: false, generation, intentEpoch });
      if (generation !== _messageRenderGeneration) return false;
      if (!rendered || intentEpoch !== _messageWindowIntentEpoch) {
        if (!rendered) { _messageWindow.start = priorStart; _messageWindow.end = priorEnd; }
        return false;
      }
      history?.scrollTo({ top: 0, behavior: "instant" });
      return true;
    }

    _messageWindowPinnedUp = false;
    _messageWindowFollowTail = true;
    cancelPendingScroll(history);
    if (_messageWindow.isAtTail()) {
      if (history) history.scrollTop = history.scrollHeight;
      return true;
    }
    const priorStart = _messageWindow.start;
    const priorEnd = _messageWindow.end;
    const intentEpoch = _messageWindowIntentEpoch;
    _messageWindow.showTail(initialTailCount(history));
    const rendered = await renderMessageWindow({ preserveScroll: false, generation, intentEpoch });
    if (generation !== _messageRenderGeneration) return false;
    if (!rendered || intentEpoch !== _messageWindowIntentEpoch) {
      if (!rendered) { _messageWindow.start = priorStart; _messageWindow.end = priorEnd; }
      _messageWindowPinnedUp = true;
      _messageWindowFollowTail = false;
      return false;
    }
    if (history) history.scrollTop = history.scrollHeight;
    scheduleTailFill(history, generation, intentEpoch);
    return true;
  });
  _messageRenderQueue = task.catch(() => undefined);
  return task;
}

export function getMessageWindowState() {
  const state = getMessageWindowContext();
  state.hasOlder = state.hasOlder || _olderLogPagerAvailable;
  return state;
}

/**
 * True when the reader has deliberately scrolled away from the tail and the view
 * is therefore NOT following new messages.
 *
 * Sending used to force-jump to the bottom unconditionally, which yanks a reader
 * who was still reading earlier output down to the newest row the instant they
 * pressed Enter -- measured as a 420 -> 3618 jump 414 ms after the optimistic
 * user row rendered. Callers that want "go to bottom only if the reader is
 * already at the tail" check this first.
 */
export function isMessageWindowPinnedUp() {
  // `_messageWindow.isAtTail()` is RECORD BOUNDS only (`visibleEnd >=
  // _records.length`), not pixels -- with every row loaded it stays true no
  // matter how far up the reader scrolled. A programmatic offset or a browser
  // restoring a position also never runs the wheel/touch handlers, so the
  // `_messageWindowPinnedUp` flag is only part of the answer. Measure the real
  // element: the offset is the only thing that describes what the reader sees.
  const history = getChatHistoryEl();
  if (history) {
    const gap = history.scrollHeight - history.scrollTop - history.clientHeight;
    if (gap > MESSAGE_WINDOW_TAIL_TOLERANCE_PX) return true;
  }
  return _messageWindowPinnedUp;
}

function updateMessageWindowIndicators(history) {
  if (!history) return;
  history
    .querySelectorAll(":scope > [data-message-window-ui]")
    .forEach((element) => element.remove());

  history.dataset.messageWindowStart = String(_messageWindow.visibleStart);
  history.dataset.messageWindowEnd = String(_messageWindow.visibleEnd);
  history.dataset.messageWindowTotal = String(_messageWindow.size);
  // Surfaced for debugging scroll reports: the loaded block size and whether the
  // window is allowed to shift (pageSize) tell paging apart from render bugs.
  history.dataset.messageWindowLimit = String(_messageWindow.initialLimit);
  history.dataset.messageWindowPageSize = String(_messageWindow.pageSize);
  history.dataset.messageWindowServerOlder = _olderLogPagerAvailable ? "1" : "0";

  if (_messageWindow.hasOlder || _olderLogPagerAvailable) {
    const older = createMessageWindowIndicator("older");
    history.insertBefore(older, history.firstChild);
  }

  if (_messageWindow.hasNewer) {
    history.appendChild(createMessageWindowIndicator("newer"));
  }
}

function setMessageWindowIndicatorLoading(history, direction, loading) {
  if (!history) return;
  let indicator = history.querySelector(
    `:scope > [data-message-window-ui="${direction}"]`,
  );
  if (!indicator && loading) {
    updateMessageWindowIndicators(history);
    indicator = history.querySelector(
      `:scope > [data-message-window-ui="${direction}"]`,
    );
  }
  if (!indicator) return;

  indicator.classList.toggle("is-loading", loading);
  indicator
    .querySelector(":scope > .three-bubble-loader")
    ?.classList.toggle("is-active", loading);
  if (loading) {
    const label = direction === "older" ? "earlier" : "newer";
    indicator.setAttribute("role", "status");
    indicator.setAttribute("aria-live", "polite");
    indicator.setAttribute("aria-label", `Loading ${label} messages`);
    indicator.removeAttribute("aria-hidden");
  } else {
    indicator.removeAttribute("role");
    indicator.removeAttribute("aria-live");
    indicator.removeAttribute("aria-label");
    indicator.setAttribute("aria-hidden", "true");
  }
}

function createMessageWindowIndicator(direction) {
  const indicator = document.createElement("div");
  const label = direction === "older" ? "earlier" : "newer";
  const isLoading = _messageWindowLoadingDirection === direction;
  indicator.className = `message-window-loader message-window-${direction}`;
  indicator.classList.toggle("is-loading", isLoading);
  indicator.dataset.messageWindowUi = direction;
  if (isLoading) {
    indicator.setAttribute("role", "status");
    indicator.setAttribute("aria-live", "polite");
    indicator.setAttribute("aria-label", `Loading ${label} messages`);
  } else {
    indicator.setAttribute("aria-hidden", "true");
  }
  indicator.appendChild(createThreeBubbleLoader({ active: isLoading }));
  const statusLabel = document.createElement("span");
  statusLabel.className = "loading-indicator-label";
  statusLabel.textContent = `Loading ${label} messages`;
  indicator.appendChild(statusLabel);
  return indicator;
}

function createMessageWindowStagingHistory(history) {
  const staging = history.cloneNode(false);
  // A staging clone must never duplicate the real `#chat-history` id: two ids
  // made `getElementById` ambiguous during a swap and tripped duplicate-id
  // checks. Every helper that matters uses the cached history reference.
  staging.removeAttribute("id");
  const historyRect = history.getBoundingClientRect();
  // Percent paddings resolve against a fixed element's containing block (the
  // viewport), not the panel width. Snapshot the live computed paddings with
  // `important` so the offscreen clone measures the same content box.
  const historyStyle = getComputedStyle(history);
  for (const side of ["top", "right", "bottom", "left"]) {
    staging.style.setProperty(
      `padding-${side}`,
      historyStyle.getPropertyValue(`padding-${side}`),
      "important",
    );
  }
  staging.classList.add("message-window-staging");
  staging.setAttribute("aria-hidden", "true");
  staging.style.position = "fixed";
  staging.style.top = "0";
  staging.style.left = "-100000px";
  staging.style.width = `${historyRect.width}px`;
  staging.style.height = `${historyRect.height}px`;
  staging.style.visibility = "hidden";
  staging.style.pointerEvents = "none";
  staging.style.contain = "layout style paint";
  delete staging.dataset.scrollerTimeout;
  delete staging.dataset.scrollerReapplySnapshot;
  delete staging.dataset.scrollingTo;
  history.after(staging);
  return staging;
}

function copyMessageWindowDataset(history, state) {
  for (const [key, value] of Object.entries(state)) {
    if (value === undefined) delete history.dataset[key];
    else history.dataset[key] = value;
  }
}

/**
 * A rebuild's clone holds the detail mode from before it rendered. When the
 * live preference changed while it rendered, the staged nodes must re-apply the
 * latest mode before the swap; when it did not, manual expansion is preserved
 * and no extra pass is paid.
 */
function stagedDetailModeRaced(currentMode, stagedMode) {
  return currentMode !== stagedMode;
}

function getMessageWindowAnchorCandidates(history) {
  // Prefer REAL row identities. A process group that is partially mounted keeps
  // a different render key per page (its first visible step), so group-key
  // anchors disappear when a page shift changes the segment. Step rows keep
  // their log identity.
  return Array.from(
    history.querySelectorAll(
      "[data-message-key], .process-group[data-render-group-key]",
    ),
  );
}

function getMessageWindowAnchorIdentity(element) {
  if (element?.dataset?.messageKey) {
    return `message:${element.dataset.messageKey}`;
  }
  if (element?.dataset?.renderGroupKey) {
    return `group:${element.dataset.renderGroupKey}`;
  }
  return null;
}

function captureMessageWindowAnchor(history) {
  const historyRect = history.getBoundingClientRect();
  const candidates = getMessageWindowAnchorCandidates(history);
  let fallback = null;

  for (let index = 0; index < candidates.length; index += 1) {
    const element = candidates[index];
    const rect = element.getBoundingClientRect();
    if (rect.height <= 0 || rect.bottom <= historyRect.top) continue;
    const anchor = {
      identity: getMessageWindowAnchorIdentity(element),
      index,
      offset: rect.top - historyRect.top,
    };
    if (rect.top < historyRect.bottom) return anchor;
    fallback ||= anchor;
  }

  return fallback;
}

function restoreMessageWindowAnchor(history, anchor) {
  if (!anchor?.identity) return false;
  const historyRect = history.getBoundingClientRect();
  const candidates = getMessageWindowAnchorCandidates(history);
  const matches = [];
  candidates.forEach((candidate, index) => {
    if (getMessageWindowAnchorIdentity(candidate) === anchor.identity) {
      matches.push(index);
    }
  });
  // A window shift legitimately moves the same message to a different index
  // (that is what paging in older items does), so the index is not part of the
  // identity. It IS still the guard against a coincidental key collision: only
  // trust the anchor when the identity is unambiguous in the new DOM.
  if (matches.length !== 1) return false;
  const element = candidates[matches[0]];
  const nextOffset = element.getBoundingClientRect().top - historyRect.top;
  history.scrollTop += nextOffset - anchor.offset;
  return true;
}

function captureMessageExpansionState(history, renderMessages = []) {
  const state = new Map();
  const byKey = new Map();
  renderMessages.forEach((message) => {
    const key = getMessageCacheKey(message);
    if (key) byKey.set(key, message);
  });
  history
    .querySelectorAll(".process-group[id], .process-step[id]")
    .forEach((element) => {
      const kind = element.classList.contains("process-group")
        ? "group"
        : "step";
      state.set(
        `${kind}:${element.id}`,
        element.classList.contains("expanded"),
      );
      if (kind === "step" && element.dataset.clicked === "true") {
        state.set(`clicked:${element.id}`, true);
      }
      if (kind === "step" && element.dataset.collapseDeadline) {
        state.set(`deadline:${element.id}`, element.dataset.collapseDeadline);
      }
    });
  history
    .querySelectorAll("[data-message-key] > .message")
    .forEach((element) => {
      const messageKey = element.parentElement.dataset.messageKey;
      // Same manual-intent rule as the incremental path: a finished answer that
      // nobody opened by hand must rebuild collapsed.
      if (!shouldRestoreExpansion(byKey.get(messageKey), element)) return;
      state.set(`message:${messageKey}`, element.classList.contains("expanded"));
    });
  return state;
}

async function restoreMessageExpansionState(history, state) {
  const pending = [];
  for (const [key, expanded] of state) {
    let element = null;
    if (key.startsWith("clicked:") || key.startsWith("deadline:")) continue;
    if (key.startsWith("group:") || key.startsWith("step:")) {
      const separator = key.indexOf(":");
      const kind = key.slice(0, separator);
      const id = key.slice(separator + 1);
      const selector = kind === "group" ? ".process-group[id]" : ".process-step[id]";
      element = Array.from(history.querySelectorAll(selector)).find(
        (candidate) => candidate.id === id,
      );
    } else if (key.startsWith("message:")) {
      const messageKey = key.slice(8);
      const container = Array.from(
        history.querySelectorAll("[data-message-key]"),
      ).find((candidate) => candidate.dataset.messageKey === messageKey);
      element = container?.querySelector(":scope > .message") || null;
    }
    if (!element || !history.contains(element)) continue;
    if (state.get(`clicked:${element.id}`)) element.dataset.clicked = "true";
    const deadline = state.get(`deadline:${element.id}`);
    if (deadline) element.dataset.collapseDeadline = deadline;
    if (typeof element.__setExpanded === "function") {
      pending.push(Promise.resolve(element.__setExpanded(expanded)));
    } else {
      element.classList.toggle("expanded", expanded);
    }
  }
  await Promise.allSettled(pending);
}

function liveProcessGroup(history) {
  const groups = history?.querySelectorAll(".process-group") || [];
  return groups[groups.length - 1] || null;
}

function resumeCurrentDetailCollapse(history) {
  if (!history || preferencesStore.detailMode !== "current") return;
  if (!isAtLiveTail(history)) return;
  const group = liveProcessGroup(history);
  if (!group) return;
  const complete = isGroupComplete(group);
  const currentStep = getCurrentStep(history);
  history.querySelectorAll(".process-step.expanded").forEach((step) => {
    if (step === currentStep || step.dataset.clicked === "true") return;
    if (complete && !step.dataset.collapseDeadline) return;
    const delay =
      STEP_COLLAPSE_DELAY[step.getAttribute("data-log-type")] ||
      STEP_COLLAPSE_DELAY.other;
    const deadline = Number(step.dataset.collapseDeadline);
    scheduleStepCollapse(
      step,
      Number.isFinite(deadline)
        ? Math.max(0, deadline - Date.now())
        : delay,
    );
  });
}

function nextAnimationFrame() {
  return new Promise((resolve) => {
    // Browsers may stop painting hidden or occluded windows. A visual layout
    // yield must not hold state synchronization until the window is repainted.
    const finish = () => {
      cancelAnimationFrame(frame);
      clearTimeout(timer);
      resolve();
    };
    const frame = requestAnimationFrame(finish);
    const timer = setTimeout(finish, 100);
  });
}

function appendToMessageGroup(
  messageContainer,
  position,
  forceNewGroup = false,
) {
  const chatHistoryEl = getChatHistoryEl();
  if (!chatHistoryEl) return;

  const lastGroup = getLastMessageGroup();
  const lastGroupType = lastGroup?.getAttribute("data-group-type");

  if (!forceNewGroup && lastGroup && lastGroupType === position) {
    lastGroup.appendChild(messageContainer);
  } else {
    const group = document.createElement("div");
    group.classList.add("message-group", `message-group-${position}`);
    group.setAttribute("data-group-type", position);
    group.appendChild(messageContainer);
    const bottomControl = chatHistoryEl.querySelector(
      ':scope > [data-message-window-ui="newer"]',
    );
    chatHistoryEl.insertBefore(group, bottomControl || null);
  }
}

function getLastProcessGroup(allowCompleted = true) {
  const lastContainer = getLastMessageGroup();
  if (!lastContainer) return null;
  const group = lastContainer.lastElementChild?.querySelector(":scope > .process-group");
  if (!group) return null;
  if (!allowCompleted && isProcessGroupComplete(group)) return null;

  return group;
}

function getOrCreateProcessGroup(
  id,
  allowCompleted = true,
  renderInfo = null,
  incomingNo = null,
) {
  const groupIdentity = renderInfo?.id || id;
  // first try direct match by ID
  const byId = getChatHistoryElementById(`process-group-${groupIdentity}`);
  if (byId) return byId;

  // Steps that arrive after the last group's answer still belong to that
  // group: the answer bubble can be written before a trailing status step, and
  // replayed/trimmed history re-adds steps once their DOM nodes are gone.
  // Opening a fresh container here left the steps below their own answer.
  //
  // Cross-turn safety comes from the message-group boundary, not from the log
  // number: both a trailing step and a new turn's first step are NEWER than the
  // group's children, but `drawMessageUser` always forces a new message-group,
  // so once a user message is rendered `getLastProcessGroup()` cannot see the
  // previous turn's group at all. A wake turn with no user row is
  // indistinguishable here and is guarded on the answer path instead
  // (`drawMessageResponse` never joins a group that already holds another
  // answer).
  const lastGroup = getLastProcessGroup();
  if (
    !renderInfo &&
    lastGroup &&
    isProcessGroupComplete(lastGroup) &&
    Number.isFinite(incomingNo)
  ) {
    const lastContainer = getLastMessageGroup();
    const isLastLeft = !!lastContainer?.querySelector(
      ":scope > .ai-container.has-process-group",
    );
    if (isLastLeft) return lastGroup;
  }

  // if not found, try to find the last process group
  const existing = !renderInfo && getLastProcessGroup(allowCompleted);
  if (existing) return existing;

  // lastly create new
  const messageContainer = document.createElement("div");
  messageContainer.classList.add(
    "message-container",
    "ai-container",
    "has-process-group",
  );

  const group = createProcessGroup(groupIdentity, renderInfo);
  if (renderInfo?.key) group.dataset.renderGroupKey = renderInfo.key;
  if (renderInfo?.trailingOnly) group.classList.add("trailing-only");
  if (renderInfo?.emptyRun) group.classList.add("empty-run");
  group.classList.add("embedded");
  messageContainer.appendChild(group);

  if (_scrollOnNextProcessGroup === "wait") {
    _scrollOnNextProcessGroup = "scroll";
  }

  appendToMessageGroup(messageContainer, "left");
  return group;
}

export function buildDetailPayload(stepData, extras = {}) {
  if (!stepData) return null;
  return {
    ...stepData,
    ...extras,
  };
}

/**
 * @param {ProcessStepArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawProcessStep({
  id,
  title,
  code,
  classes,
  kvps,
  content,
  contentClasses,
  actionButtons = [],
  log,
  allowCompletedGroup = false,
  ...additional
}) {
  // group and steps DOM elements
  // Type-scoped: a subordinate response shares the GEN record's id and must not overwrite the GEN step
  const stepId = `process-step-${log.type}-${id}`;
  let step = getChatHistoryElementById(stepId);

  const renderInfo = log[PROCESS_GROUP_RENDER_INFO];
  const group =
    getStepProcessGroup(step) ||
    getOrCreateProcessGroup(
      id,
      allowCompletedGroup,
      renderInfo,
      Number(log?.no),
    );
  if (renderInfo) {
    // A later process step can promote a previously standalone live utility
    // into a substantive unit when the full cache is reclassified.
    group.classList.remove("utility-only");
    if (renderInfo.turnKey) {
      group.dataset.turnCurrent =
        renderInfo.turnKey === _messageCurrentTurnKey ? "1" : "0";
    }
    if (renderInfo.complete) group.setAttribute("data-group-complete", "true");
    group.classList.toggle("trailing-only", Boolean(renderInfo.trailingOnly));
    group.classList.toggle("empty-run", Boolean(renderInfo.emptyRun));
  } else if (log.type === "util") {
    // Standalone utilities are not part of a substantive render unit. Mark
    // them directly from the full-log classifier instead of inferring group
    // visibility from whichever child steps happen to be mounted so far.
    group.classList.add("utility-only");
  }
  const stepsContainer = group.querySelector(".process-steps");

  const isNewStep = !step;
  const isGroupComplete = isProcessGroupComplete(group);

  // Set start timestamp on group when first step is created
  if (
    isNewStep &&
    !group.hasAttribute("data-start-timestamp") &&
    log.timestamp
  ) {
    group.setAttribute("data-start-timestamp", String(log.timestamp));
  }

  if (!step) {
    // create the base DOM element for the step
    step = document.createElement("div");
    step.id = stepId;
    step.classList.add("process-step");

    // set data attributes of the step
    step.setAttribute("data-log-type", log.type);
    step.setAttribute("data-step-id", String(id));
    step.setAttribute("data-agent-number", log.agentno);

    // Milliseconds for duration calculation. `timeToMs` normalises the three
    // shapes the log can carry; a bare `timestamp * 1000` produced "NaN" for an
    // ISO string and multiplied an already-millisecond value by 1000.
    if (log.timestamp) {
      const startedMs = timeToMs(log.timestamp);
      if (startedMs) step.setAttribute("data-timestamp", String(Math.round(startedMs)));
    }

    // apply step classes
    if (classes) step.classList.add(...classes);

    let appendTarget = stepsContainer;
    
    // grouping subordinate chain under the delegation call
    // for now disabled, let's keep the UI simple and unified for now
    // const parentStep = findParentDelegationStep(group, log.agentno);
    // if (parentStep) {
    //   appendTarget = getNestedContainer(parentStep);
    //   step.classList.add("nested-step");
    // }

    // remove any existing shiny-text from group
    group
      .querySelectorAll(".process-step .step-title.shiny-text")
      .forEach((el) => {
        el.classList.remove("shiny-text");
      });

    // insert step
    appendTarget.appendChild(step);

    // expand all or current step based on settings
    const detailMode = preferencesStore.detailMode;
    // const isActiveGroup = group.classList.contains("active");

    //expand all
    if (detailMode === "expanded") {
      toggleStepCollapse(step, true);
      // expand current step and schedule collapse of previous
    } else if (
      detailMode === "current" &&
      !isMassRender() &&
      !isGroupComplete
    ) {
      stepsContainer
        .querySelectorAll(".process-step.expanded")
        .forEach((expandedStep) => {
          const delay =
            STEP_COLLAPSE_DELAY[expandedStep.getAttribute("data-log-type")] ||
            STEP_COLLAPSE_DELAY.other;
          console.log(
            "collapsing",
            expandedStep.getAttribute("data-log-type"),
            delay,
          );
          scheduleStepCollapse(expandedStep, delay);
        });
      toggleStepCollapse(step, true);
    }

    // create step header
    const stepHeader = ensureChild(
      step,
      ".process-step-header",
      "div",
      "process-step-header",
    );
  }

  // is step expanded?
  const isExpanded = step.classList.contains("expanded");
  const shouldRenderDetail =
    isExpanded && group.classList.contains("expanded");

  // create step header
  const stepHeader = ensureChild(
    step,
    ".process-step-header",
    "div",
    "process-step-header",
  );

  // Keep the lightweight detail shell and action hooks mounted for extensions,
  // but materialize text-heavy detail content only while the step is expanded.
  const stepDetail = ensureChild(
    step,
    ".process-step-detail",
    "div",
    "process-step-detail",
  );
  // set click handlers
  setupProcessStepHandlers(step, stepHeader);

  // header row - expand icon
  ensureChild(stepHeader, ".step-expand-icon", "span", "step-expand-icon");

  // header row - status badge
  const badge = ensureChild(stepHeader, ".step-badge", "span", "step-badge");

  // set code class if changed
  const prevCode = step.getAttribute("data-step-code");
  if (prevCode !== code) {
    if (prevCode) step.classList.remove(prevCode);
    step.setAttribute("data-step-code", code);
    step.classList.add(code);
    badge.innerText = code;
  }

  // header row - title
  const titleEl = ensureChild(stepHeader, ".step-title", "span", "step-title");
  titleEl.textContent = title;

  // Render action buttons: get/create container, clear, append
  const stepActionBtns = ensureChild(
    stepDetail,
    ".step-detail-actions",
    "div",
    "step-detail-actions",
    "step-action-buttons",
  );
  syncActionButtons(stepActionBtns, actionButtons);

  let detailResult = {
    content: undefined,
    contentScroller: null,
    kvpsTable: null,
  };
  if (shouldRenderDetail) {
    detailResult = renderProcessStepDetail({
      stepDetail,
      kvps,
      content,
      contentClasses,
      code,
    });
  } else {
    discardProcessStepDetail(step);
  }

  // update the process grop header by this step
  updateProcessGroupHeader(group);

  // remove shine from previous steps and add to this one if new and not completed
  if (isNewStep && !isGroupComplete) {
    group
      .querySelectorAll(".step-title.shiny-text")
      .forEach((el) => {
        el.classList.remove("shiny-text");
      });
    titleEl.classList.add("shiny-text");
  }

  // return anything useful
  return {
    element: step,
    actionButtons,
    step,
    detail: stepDetail,
    content: detailResult.content,
    contentScroller: detailResult.contentScroller,
    kvpsTable: detailResult.kvpsTable,
    isExpanded,
    detailPending: !shouldRenderDetail,
  };
}

function renderProcessStepDetail({
  stepDetail,
  kvps,
  content,
  contentClasses,
  code,
}) {
  let stepDetailScroll = stepDetail.querySelector(
    ":scope > .process-step-detail-scroll",
  );
  if (!stepDetailScroll) {
    stepDetailScroll = document.createElement("div");
    stepDetailScroll.classList.add("process-step-detail-scroll");
    stepDetail.insertBefore(
      stepDetailScroll,
      stepDetail.querySelector(":scope > .step-detail-actions"),
    );
  }

  const detailScroller = new Scroller(stepDetailScroll, {
    smooth: code !== "GEN" && !isMassRender(),
    toleranceRem: 4,
  });
  const kvpsTable = drawKvpsIncremental(stepDetailScroll, kvps);

  let stepDetailContent;
  if (content) {
    stepDetailContent = ensureChild(
      stepDetailScroll,
      ".process-step-detail-content",
      "p",
      "process-step-detail-content",
      ...(contentClasses || []),
    );
    const applyStepContent = () => {
      stepDetailContent.innerHTML = adjustStepContent(content);
    };
    if (hasSelectionInside(stepDetailContent)) {
      queueContentRender(stepDetailContent, applyStepContent);
    } else {
      applyStepContent();
    }
  } else {
    stepDetailScroll
      .querySelector(":scope > .process-step-detail-content")
      ?.remove();
  }

  detailScroller.reApplyScroll();
  return {
    content: stepDetailContent,
    contentScroller: detailScroller,
    kvpsTable,
  };
}

/**
 * True when removing this step's detail would move text the reader is looking at:
 * the step sits above the viewport. Native anchoring compensates the height
 * change (see `preserveScrollAcrossCollapse`), but the content itself is still
 * discarded while the reader is one scroll away from it, so the guard stays.
 */
function stepIsAboveViewport(step) {
  const history = getChatHistoryEl();
  if (!history || !step || !history.contains(step)) return false;
  if (history.classList.contains("message-window-staging")) return false;
  return step.getBoundingClientRect().bottom <= history.getBoundingClientRect().top + 1;
}

function discardProcessStepDetail(step, { force = false } = {}) {
  if (!step) return;
  // Collapsing or emptying a step above the viewport shrinks the content the
  // reader already scrolled past; the view then slides up under them. Keep the
  // detail until they scroll back to it.
  if (!force && stepIsAboveViewport(step)) return;
  const remove = () => {
    if (!force && stepIsAboveViewport(step)) return;
    if (!force && step.classList.contains("expanded")) return;
    if (
      force &&
      step.classList.contains("expanded") &&
      step.closest(".process-group")?.classList.contains("expanded")
    ) {
      return;
    }
    step
      .querySelector(":scope > .process-step-detail > .process-step-detail-scroll")
      ?.remove();
  };

  if (isMassRender()) remove();
  else setTimeout(remove, 250);
}

function adjustStepContent(content) {
  content = escapeHTML(content);
  content = convertPathsToLinks(content);
  return content;
}

/**
 * Apply a collapse/expand toggle.
 *
 * Collapsing a step above the viewport removes height the reader already scrolled
 * past, and the detail node is dropped 250 ms later. `#chat-history` uses native
 * scroll anchoring, so the browser compensates for that; correcting it here as
 * well moved the view twice, the opposite direction (measured after anchoring was
 * enabled). The "never discard detail above the viewport" guard lives in
 * `discardProcessStepDetail`.
 */
function preserveScrollAcrossCollapse(step, mutate) {
  const history = getChatHistoryEl();
  if (!history || !step || !history.contains(step)) {
    mutate();
    return;
  }
  mutate();
}

function toggleStepCollapse(step, expanded) {
  if (!step) return;

  let nextExpanded = expanded;
  if (nextExpanded === undefined || nextExpanded === null) {
    nextExpanded = !step.classList.contains("expanded");
  }
  nextExpanded = Boolean(nextExpanded);

  const apply = () => {
    step.classList.toggle("expanded", nextExpanded);

    if (nextExpanded) {
      if (step.querySelector(".process-step-detail-scroll")) return null;
      return materializeProcessStepDetail(step);
    }

    const scroller = step.querySelector(".process-step-detail-scroll");
    if (scroller) scroller.scrollTop = 0;
    discardProcessStepDetail(step);
    return undefined;
  };

  // Expanding grows content below the step, which never shifts what the user is
  // reading; only the collapse path needs compensation.
  return nextExpanded ? apply() : preserveScrollAcrossCollapse(step, apply);
}

function materializeProcessStepDetail(step) {
  if (!step || typeof step.__renderDetail !== "function") return null;
  if (step.__detailRenderPromise) return step.__detailRenderPromise;

  step.__detailRenderPromise = Promise.resolve(step.__renderDetail()).finally(
    () => {
      delete step.__detailRenderPromise;
    },
  );
  return step.__detailRenderPromise;
}

function renderPostFinalMessage({ id, type, heading, content, kvps }) {
  const displayKvps = {};
  if (kvps && typeof kvps === "object") {
    for (const [key, value] of Object.entries(kvps)) {
      if (key === "finished" || key === "response_completed_at") continue;
      displayKvps[key] = value;
    }
  }
  const contentText = String(content ?? "");
  const title =
    cleanStepTitle(heading || contentText, 80) ||
    String(type || "Update");
  const actionButtons = contentText.trim()
    ? [
        createActionButton("copy", "", () => copyToClipboard(contentText)),
        createActionButton("speak", "", () => ttsService.speak(contentText)),
      ].filter(Boolean)
    : [];
  const element = drawStandaloneMessage({
    id,
    heading: title,
    content: contentText,
    position: "left",
    containerClasses: ["ai-container", "post-final-message-container"],
    mainClass: "message-post-final",
    messageClasses: ["message-ai"],
    contentClasses: [],
    markdown: true,
    latex: true,
    kvps: Object.keys(displayKvps).length ? displayKvps : null,
    actionButtons,
  });
  return { element, actionButtons };
}

function drawStandaloneMessage({
  id,
  heading,
  content,
  position = "mid",
  forceNewGroup = false,
  containerClasses = [],
  mainClass = "",
  messageClasses = [],
  contentClasses = [],
  markdown = false,
  latex = false,
  kvps = null,
  actionButtons = [],
}) {
  // end last process group on any standalone messge
  completeLastProcessGroup();

  const container = getOrCreateMessageContainer(
    id,
    position,
    containerClasses,
    forceNewGroup,
  );
  const messageDiv = _drawMessage({
    messageContainer: container,
    heading,
    content,
    kvps,
    messageClasses,
    contentClasses,
    markdown,
    latex,
    mainClass,
  });

  // Collapsible with action buttons
  // `:scope >` matters. An unscoped `.step-action-buttons` matched the actions
  // div that `adjustMarkdownRender` creates INSIDE `.markdown-block-wrap`, so the
  // message-level buttons (copy response, speak, expand) were appended into the
  // first code block's action bar. Measured: block AAAA had 1 action div holding
  // 4 buttons — three of them copying the whole response or a message id. The
  // sibling paths at :2887 and :3046 already used the scoped form.
  setupCollapsible(
    messageDiv,
    ":scope > .step-action-buttons",
    false,
    actionButtons,
  );

  return container;
}

// draw a message with a specific type
export function _drawMessage({
  messageContainer,
  heading,
  content,
  kvps = null,
  messageClasses = [],
  contentClasses = [],
  markdown = false,
  latex = false,
  mainClass = "",
  smoothStream = false,
  streaming = false,
}) {
  // Find existing message div or create new one
  let messageDiv = messageContainer.querySelector(".message");
  if (!messageDiv) {
    messageDiv = document.createElement("div");
    messageDiv.classList.add("message");
    messageContainer.appendChild(messageDiv);
  }

  // Update message classes (preserve collapsible state)
  const preserve = ["message-collapsible", "expanded", "has-overflow"]
    .filter((c) => messageDiv.classList.contains(c))
    .join(" ");
  messageDiv.className = `message ${mainClass} ${messageClasses.join(" ")} ${preserve}`;

  // Handle heading (important for error/rate_limit messages that show context)
  if (heading) {
    let headingElement = messageDiv.querySelector(".msg-heading");
    if (!headingElement) {
      headingElement = document.createElement("div");
      headingElement.classList.add("msg-heading");
      messageDiv.insertBefore(headingElement, messageDiv.firstChild);
    }

    let headingH4 = headingElement.querySelector("h4");
    if (!headingH4) {
      headingH4 = document.createElement("h4");
      headingElement.appendChild(headingH4);
    }
    headingH4.innerHTML = convertIcons(escapeHTML(heading));
  } else {
    // Remove heading if it exists but heading is null
    const existingHeading = messageDiv.querySelector(".msg-heading");
    if (existingHeading) {
      existingHeading.remove();
    }
  }

  // Find existing body div or create new one
  let bodyDiv = messageDiv.querySelector(".message-body");
  if (!bodyDiv) {
    bodyDiv = document.createElement("div");
    bodyDiv.classList.add("message-body");
    messageDiv.appendChild(bodyDiv);
  }

  // reapply scroll position or autoscroll
  bodyDiv.dataset.scrollStabilization = "1";
  // Responses grow in the chat viewport; their body has no independent scroll area.
  const scroller = mainClass === "message-agent-response"
    ? null
    : new Scroller(bodyDiv, { smooth: !isMassRender() });

  const contentText = String(content ?? "");
  const lazyContent =
    _windowedRender &&
    contentText.length + estimateKvpTextSize(kvps) > LAZY_MESSAGE_PREVIEW_CHARS;
  const contentOptions = {
    bodyDiv,
    content: contentText,
    kvps,
    contentClasses,
    markdown,
    latex,
    smoothStream,
    streaming,
  };

  if (lazyContent) {
    messageDiv.classList.add("lazy-content");
    delete messageDiv.__lazyRenderedExpanded;
    messageDiv.__renderLazyContent = (expanded) => {
      if (messageDiv.__lazyRenderedExpanded === Boolean(expanded)) return;
      messageDiv.__lazyRenderedExpanded = Boolean(expanded);
      renderStandaloneMessageContent({
        ...contentOptions,
        content: expanded
          ? contentText
          : `${contentText.slice(0, LAZY_MESSAGE_PREVIEW_CHARS)}\n\n…`,
        kvps: expanded ? kvps : null,
        smoothStream: false,
      });
    };
    messageDiv.__renderLazyContent(
      messageDiv.classList.contains("expanded"),
    );
  } else {
    messageDiv.classList.remove("lazy-content");
    delete messageDiv.__renderLazyContent;
    delete messageDiv.__lazyRenderedExpanded;
    renderStandaloneMessageContent(contentOptions);
  }

  // reapply scroll position or reset for collapsed
  if (scroller) {
    messageDiv.classList.contains("expanded")
      ? scroller.reApplyScroll()
      : (bodyDiv.scrollTop = 0);
  }

  return messageDiv;
}

function renderStandaloneMessageContent({
  bodyDiv,
  content,
  kvps,
  contentClasses = [],
  markdown,
  latex,
  smoothStream,
  streaming = false,
}) {
  drawKvpsIncremental(bodyDiv, kvps);
  if (!content || !content.trim()) {
    bodyDiv.querySelector(".msg-content")?.remove();
    return;
  }

  // Streaming responses arrive with kvps.finished === false. Markdown parsing +
  // sanitising the whole answer on every state push is O(n) and grows with the
  // reply, so stream append-only plain text and do the markdown pass once when
  // the item finishes.
  if (markdown && streaming) {
    let streamDiv = bodyDiv.querySelector(".msg-content[data-streaming='1']");
    if (!streamDiv) {
      bodyDiv.querySelectorAll(".msg-content").forEach((node) => node.remove());
      streamDiv = document.createElement("div");
      streamDiv.className = `msg-content ${contentClasses.join(" ")}`;
      streamDiv.style.whiteSpace = "pre-wrap";
      streamDiv.dataset.streaming = "1";
      bodyDiv.appendChild(streamDiv);
    }
    const previous = streamDiv.textContent || "";
    const applyStream = () => {
      // Re-read at apply time: the deferral may fire long after this push.
      const current = streamDiv.textContent || "";
      if (content.startsWith(current)) {
        // Append-only: one text node, no parse, no DOM rebuild. Appending does not
        // invalidate a selection anchored earlier in the node, so it is always safe.
        const node =
          streamDiv.firstChild ||
          streamDiv.appendChild(document.createTextNode(""));
        node.appendData(content.slice(current.length));
        return;
      }
      streamDiv.textContent = content;
    };
    if (!content.startsWith(previous) && hasSelectionInside(streamDiv)) {
      // Never DROP a rewrite just because the reader has text selected: before,
      // this returned without applying anything, so the transcript silently
      // diverged from the log until the next push. Defer until the selection ends.
      queueContentRender(streamDiv, applyStream);
      return;
    }
    applyStream();
    return;
  }

  if (markdown) {
    // Finished (or non-streaming) content: drop the streaming node and render
    // markdown once.
    bodyDiv.querySelectorAll(".msg-content[data-streaming='1']").forEach((node) => node.remove());
    let contentDiv = bodyDiv.querySelector(".msg-content");
    if (!contentDiv || contentDiv.tagName === "PRE") {
      contentDiv?.remove();
      contentDiv = document.createElement("div");
      bodyDiv.appendChild(contentDiv);
    }
    contentDiv.className = `msg-content ${contentClasses.join(" ")}`;

    let processedContent = content;
    if (latex) processedContent = convertLatexDelimiters(processedContent);
    processedContent = convertImageTags(processedContent);
    processedContent = convertImgFilePaths(processedContent);
    processedContent = convertFilePaths(processedContent);
    processedContent = marked.parse(processedContent, { breaks: true });
    processedContent = sanitizeHtml(processedContent, {
      allowDataImages: true,
      allowLatex: latex,
    });
    processedContent = convertPathsToLinks(processedContent);
    processedContent = addBlankTargetsToLinks(processedContent);

    const applyMarkdown = () => {
      if (smoothStream) smoothRender(contentDiv, processedContent);
      else contentDiv.innerHTML = processedContent;
      if (latex) renderLatexElements(contentDiv);
      adjustMarkdownRender(contentDiv);
    };
    if (hasSelectionInside(contentDiv)) queueContentRender(contentDiv, applyMarkdown);
    else applyMarkdown();
    return;
  }

  let preElement = bodyDiv.querySelector(".msg-content");
  if (!preElement || preElement.tagName !== "PRE") {
    preElement?.remove();
    preElement = document.createElement("pre");
    preElement.style.whiteSpace = "pre-wrap";
    preElement.style.wordBreak = "break-word";
    bodyDiv.appendChild(preElement);
  }
  preElement.className = `msg-content ${contentClasses.join(" ")}`;

  const applyPre = () => {
    if (smoothStream) smoothRender(preElement, convertHTML(content));
    else preElement.innerHTML = convertHTML(content);
  };
  if (hasSelectionInside(preElement)) queueContentRender(preElement, applyPre);
  else applyPre();
}

function estimateKvpTextSize(kvps) {
  if (!kvps) return 0;
  try {
    return JSON.stringify(kvps)?.length || 0;
  } catch {
    return LAZY_MESSAGE_PREVIEW_CHARS + 1;
  }
}

export { addBlankTargetsToLinks };

/**
 * Safe client-side plain-text fallback renderer for when custom or built-in handlers throw.
 *
 * @param {Record<string, any>} [args]
 * @returns {MessageHandlerResult}
 */
export function drawClientTextFallback(args = {}) {
  const { id = String(Date.now()), type = "message", heading, content, kvps } = args;
  const contentText = typeof content === "string"
    ? content
    : (content != null ? JSON.stringify(content, null, 2) : "");
  const fallbackHeading = heading || `Message (${type || "unknown"})`;

  const actionButtons = contentText.trim()
    ? [createActionButton("copy", "", () => copyToClipboard(contentText))].filter(Boolean)
    : [];

  const element = drawStandaloneMessage({
    id,
    heading: fallbackHeading,
    content: contentText,
    position: "left",
    containerClasses: ["ai-container", "fallback-message-container"],
    mainClass: "message-fallback",
    messageClasses: ["message-ai", "message-fallback-box"],
    contentClasses: ["msg-fallback-content"],
    kvps: kvps || null,
    actionButtons,
  });

  return { element, actionButtons };
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawMessageDefault({
  id,
  heading,
  content,
  kvps = null,
  ...additional
}) {
  const contentText = String(content ?? "");
  const actionButtons = contentText.trim()
    ? [
        createActionButton("copy", "", () => copyToClipboard(contentText)),
        createActionButton("speak", "", () => ttsService.speak(contentText)),
      ].filter(Boolean)
    : [];

  const element = drawStandaloneMessage({
    id,
    heading,
    content,
    position: "left",
    containerClasses: ["ai-container"],
    mainClass: "message-default",
    messageClasses: ["message-ai"],
    contentClasses: ["msg-json"],
    kvps,
    actionButtons,
  });

  return { element, actionButtons };
}

/**
 * Body prose for an agent step. Only a content-only row (no reasoning,
 * thoughts or tool call) contributes text, so ordinary generation steps never
 * duplicate the answer. Native JSON envelopes and a title-identical echo are
 * rejected. Exported for the focused behavior test.
 */
export function agentStepContent({
  content,
  kvps = undefined,
  reasoningText = "",
  title = "",
}) {
  if (!isRenderableAgentContent(content)) return undefined;
  if (kvps?.thoughts || kvps?.tool_name) return undefined;
  if (String(reasoningText).trim()) return undefined;
  const text = String(content).trim();
  if (text === String(title ?? "").trim()) return undefined;
  return text;
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawMessageAgent({
  id,
  type,
  heading,
  content,
  kvps = undefined,
  timestamp = undefined,
  agentno = 0,
  ...additional
}) {
  const title = cleanStepTitle(
    /^(?:A\d+: )?Superseded$/.test(heading || "")
      ? heading.replace("Superseded", "LLM call") : heading,
  );
  // `finished` is render bookkeeping (streaming vs done), never content.
  const reservedKeys = new Set(["thoughts", "step", "reasoning", "tool_name", "tool_args", "args", "headline", "finished"]);
  let displayKvps = {};
  // Reasoning is collected on every native turn and was previously dropped here,
  // so a 13.6 s think showed an empty answer bubble and then a burst -- the
  // "answer appears out of nowhere" report. Show it like `thoughts`: labelled,
  // and only while the step is still running so finished steps do not carry a
  // multi-thousand-character block. `finished` arrives on the same row.
  // Reasoning is collected on every native turn and was previously dropped here, so
  // a 13.6 s think showed an empty bubble then a burst -- the "answer appears out
  // of nowhere" report. Show it like `thoughts`, but only while the turn is live:
  // the agent step carries no terminal flag of its own, and a finished step must
  // not keep a multi-thousand-character block on screen.
  const reasoningText = String(kvps?.reasoning ?? "").trim();
  const renderGroup = arguments[0][PROCESS_GROUP_RENDER_INFO];
  const renderGroupIsCurrent =
    !renderGroup?.turnKey || renderGroup.turnKey === _messageCurrentTurnKey;
  if (reasoningText && isTurnLive() && renderGroupIsCurrent && !kvps?.thoughts) {
    displayKvps["icon://psychology[Reasoning]"] = reasoningText;
  }
  if (kvps?.thoughts) displayKvps["icon://lightbulb[Thoughts]"] = kvps.thoughts;
  const isResponse = kvps?.tool_name === "response";
  if (preferencesStore.showToolArgs && !isResponse) {
    if (kvps?.tool_name) displayKvps["icon://build[Tool]"] = kvps.tool_name;
    const toolArgs = kvps?.tool_args ?? kvps?.args;
    if (toolArgs) {
      Object.entries(toolArgs).forEach(([key, value]) => {
        if (!reservedKeys.has(key)) displayKvps[key] = value;
      });
    }
  }
  if (kvps?.step) displayKvps["icon://step[Step]"] = kvps.step;
  if (kvps?.["Rubric gate"]) displayKvps["Rubric gate"] = kvps["Rubric gate"];
  const thoughtsText = String(kvps?.thoughts ?? "");
  const headerLabels = [
    kvps?.tool_name && { label: kvps.tool_name, class: "tool-name-badge" },
  ].filter(Boolean);
  const actionButtons = [
    createActionButton("detail", "", () =>
      stepDetailStore.showStepDetail(
        buildDetailPayload(arguments[0], { headerLabels }),
      ),
    ),
  ];

  if (thoughtsText.trim()) {
    actionButtons.push(
      createActionButton("copy", "", () => copyToClipboard(thoughtsText)),
    );
    actionButtons.push(
      createActionButton("speak", "", () => ttsService.speak(thoughtsText)),
    );
  }

  const result = drawProcessStep({
    id,
    title,
    code: "GEN",
    classes: undefined,
    kvps: displayKvps,
    content: agentStepContent({ content, kvps, reasoningText, title }),
    actionButtons,
    log: arguments[0],
  });
  return result;
}

function normalizeComparableText(value) {
  return String(value ?? "").replace(/\s+/g, " ").trim();
}

/**
 * A streamed commentary can be logged twice: as the generation step heading and
 * as the plain root answer body. The answer must keep the text; the step keeps
 * its real function but must not repeat the answer as its visible label.
 */
function isDuplicateGenerationTitle(titleText, bodyText) {
  const title = normalizeComparableText(titleText);
  const body = normalizeComparableText(bodyText);
  if (!title || !body) return false;
  if (title === body) return true;
  // `cleanStepTitle` truncates long headings with an ellipsis; still a duplicate
  // when the visible body starts with exactly that text.
  const unellipsized = title.replace(/(?:\.\.\.|…)$/, "").trim();
  return unellipsized.length >= 24 && body.startsWith(unellipsized);
}

function regularizeDuplicateGenerationStep(container, bodyText) {
  const history = getChatHistoryEl();
  if (!container || !history) return;
  const body = normalizeComparableText(bodyText);
  if (!body) return;

  const candidates = new Set();
  // The run directly before this answer holds the generation step that produced
  // it. Same-id lookup covers a step rendered in another page of the same unit.
  let node = container.previousElementSibling;
  while (node) {
    const group = node.matches?.(".process-group")
      ? node
      : node.querySelector?.(":scope > .process-group");
    if (group) {
      const agentSteps = group.querySelectorAll(
        '.process-step[data-log-type="agent"]',
      );
      if (agentSteps.length) candidates.add(agentSteps[agentSteps.length - 1]);
      break;
    }
    node = node.previousElementSibling;
  }
  if (container.id) {
    const id = container.id.replace(/^message-/, "");
    if (id) {
      history
        .querySelectorAll('.process-step[data-log-type="agent"][data-step-id]')
        .forEach((step) => {
          if (String(step.dataset.stepId) === String(id)) candidates.add(step);
        });
    }
  }

  candidates.forEach((step) => {
    const titleEl = step.querySelector(".step-title");
    if (!titleEl) return;
    if (!isDuplicateGenerationTitle(titleEl.textContent, body)) return;
    titleEl.textContent = "Working…";
    step.dataset.stepTitleNeutral = "1";
  });
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawMessageResponse({
  id,
  type,
  heading,
  content,
  kvps = undefined,
  timestamp = undefined,
  agentno = 0,
  ...additional
}) {
  // response of subordinate agent - render as process step
  if (agentno && agentno > 0) {
    const title = getStepTitle(heading, content, type);
    const contentText = String(content ?? "");
    const actionButtons = contentText.trim()
      ? [
          createActionButton("copy", "", () => copyToClipboard(contentText)),
          createActionButton("speak", "", () => ttsService.speak(contentText)),
        ].filter(Boolean)
      : [];
    return drawProcessStep({
      id,
      title,
      code: "RES",
      kvps: {},
      type,
      heading,
      content,
      timestamp,
      agentno,
      actionButtons,
      log: arguments[0],
    });
  }

  // Root answers are standalone rows in log order. A run NEVER co-owns an
  // answer: every root response closes the run before it and starts a fresh
  // row, so commentary/final consecutive answers stay distinct, a completed run
  // cannot swallow the next turn's answer, and replay keeps creation order.
  const existingContainer = getChatHistoryElementById(`message-${id}`);
  if (!existingContainer) {
    // First render of this answer: the run immediately before it is done.
    completeLastProcessGroup({ force: true });
  }
  const container = existingContainer ||
    getOrCreateMessageContainer(id, "left");

  // Hoisted: the collapse decision below needs the same flag.
  const responseStreaming = kvps?.finished === false;
  const messageDiv = _drawMessage({
    messageContainer: container,
    heading: undefined,
    content,
    // `finished: false` marks a live stream; pass it as a flag instead of kvps so
    // the kvps table never renders bookkeeping ('finished true') in the answer.
    streaming: responseStreaming,
    kvps: undefined,
    messageClasses: [],
    contentClasses: [],
    markdown: true,
    latex: true,
    mainClass: "message-agent-response",
    smoothStream: false, // smooth render disabled, not reliable yet !isMassRender(), // stream smoothly if not in mass render mode
  });

  // Collapsible with action buttons
  const responseText = String(content ?? "");
  const responseActionButtons = responseText.trim()
    ? [
        createActionButton("copy", "", () => copyToClipboard(responseText)),
        createActionButton("speak", "", () => ttsService.speak(responseText)),
      ].filter(Boolean)
    : [];
  // Expand ONLY while the answer is still streaming.
  //
  // `!isMassRender()` alone made a live answer start expanded (massRender is
  // false during a turn) and a replayed one start collapsed (massRender is true
  // on replay) -- so "Show more" only appeared after a reload. Tying it to
  // `streaming` gives the same end state in both paths: open while text is
  // arriving, collapsed the moment the finished push lands.
  setupCollapsible(
    messageDiv,
    ":scope > .step-action-buttons",
    responseStreaming && !isMassRender(),
    responseActionButtons,
  );

  // The answer keeps the text; the generation step must not duplicate it.
  regularizeDuplicateGenerationStep(container, content);

  return { element: container, actionButtons: responseActionButtons };
}

export function drawMessageModelSetupGate({ id }) {
  const container = getOrCreateMessageContainer(id, "left");
  container.classList.add("model-setup-gate-container");
  container.innerHTML = "";

  const messageDiv = document.createElement("div");
  messageDiv.className = "message message-agent-response model-setup-gate-message";

  const component = document.createElement("x-component");
  component.setAttribute("path", "chat/model-setup-gate.html");
  messageDiv.appendChild(component);
  container.appendChild(messageDiv);

  return { element: container };
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawMessageUser({
  id,
  heading,
  content,
  kvps = null,
  ...additional
}) {
  // end last process group on any user message
  completeLastProcessGroup();

  const messageContainer = getOrCreateMessageContainer(
    id,
    "right",
    ["user-container"],
    true,
  );

  // Find existing message div or create new one
  let messageDiv = messageContainer.querySelector(".message");
  if (!messageDiv) {
    messageDiv = document.createElement("div");
    messageDiv.classList.add("message", "message-user");
    messageContainer.appendChild(messageDiv);
  } else {
    // Ensure it has the correct classes if it already exists
    messageDiv.className = "message message-user";
  }

  // Handle content
  let textDiv = messageDiv.querySelector(".message-text");
  if (content && content.trim().length > 0) {
    if (!textDiv) {
      textDiv = document.createElement("div");
      textDiv.classList.add("message-text");
      messageDiv.appendChild(textDiv);
    }
    let spanElement = textDiv.querySelector("pre");
    if (!spanElement) {
      spanElement = document.createElement("pre");
      textDiv.appendChild(spanElement);
    }
    spanElement.innerHTML = escapeHTML(content);
  } else {
    if (textDiv) textDiv.remove();
  }

  // Handle attachments
  let attachmentsContainer = messageDiv.querySelector(".attachments-container");
  if (kvps && kvps.attachments && kvps.attachments.length > 0) {
    if (!attachmentsContainer) {
      attachmentsContainer = document.createElement("div");
      attachmentsContainer.classList.add("attachments-container");
      messageDiv.appendChild(attachmentsContainer);
    }
    // Important: Clear existing attachments to re-render, preventing duplicates on update
    attachmentsContainer.innerHTML = "";

    kvps.attachments.forEach((attachment) => {
      const attachmentDiv = document.createElement("div");
      attachmentDiv.classList.add("attachment-item");

      const displayInfo = attachmentsStore.getAttachmentDisplayInfo(attachment);

      if (displayInfo.isImage) {
        attachmentDiv.classList.add("image-type");

        const img = document.createElement("img");
        img.src = displayInfo.previewUrl;
        img.alt = displayInfo.filename;
        img.classList.add("attachment-preview");
        img.style.cursor = "pointer";

        attachmentDiv.appendChild(img);
      } else {
        // Render as file tile with title and icon
        attachmentDiv.classList.add("file-type");

        // File icon
        if (
          displayInfo.previewUrl &&
          displayInfo.previewUrl !== displayInfo.filename
        ) {
          const iconImg = document.createElement("img");
          iconImg.src = displayInfo.previewUrl;
          iconImg.alt = `${displayInfo.extension} file`;
          iconImg.classList.add("file-icon");
          attachmentDiv.appendChild(iconImg);
        }

        // File title
        const fileTitle = document.createElement("div");
        fileTitle.classList.add("file-title");
        fileTitle.textContent = displayInfo.filename;

        attachmentDiv.appendChild(fileTitle);
      }

      attachmentDiv.addEventListener("click", displayInfo.clickHandler);

      // @ts-ignore
      attachmentsContainer.appendChild(attachmentDiv);
    });
  } else {
    if (attachmentsContainer) attachmentsContainer.remove();
  }

  // Render heading below message, if provided
  let headingElement = messageDiv.querySelector(".message-user-heading");
  if (heading && heading.trim() && heading.trim() !== "User message") {
    if (!headingElement) {
      headingElement = document.createElement("div");
      headingElement.className = "message-user-heading shiny-text";
    }
    headingElement.textContent = heading;
    messageDiv.appendChild(headingElement);
  } else if (headingElement) {
    headingElement.remove();
  }

  // Render action buttons: get/create container, clear, append
  const userText = String(content ?? "");
  const userActionButtons = userText.trim()
    ? [
        createActionButton("copy", "", () => copyToClipboard(userText)),
        createActionButton("speak", "", () => ttsService.speak(userText)),
      ].filter(Boolean)
    : [];
  setupCollapsible(
    messageDiv,
    ":scope > .step-action-buttons",
    false,
    userActionButtons,
    ":scope > .message-text",
  );

  // Exactly one whole-turn status directly after this user row. It is keyed by
  // the user identity, so later pushes and window remounts update it in place
  // instead of minting a second status for the same turn.
  const turn = getTurnInfoForMessage(arguments[0]) || {
    key: getMessageCacheKey(arguments[0]) || `user:${String(id)}`,
    current: false,
    start: arguments[0]?.timestamp ?? null,
    end: null,
    last: arguments[0]?.timestamp ?? null,
    steps: 0,
    stopped: false,
    completed: false,
    streaming: false,
    partial: false,
    serverExact: false,
  };
  renderTurnStatus(messageContainer, turn);

  return { element: messageContainer, actionButtons: userActionButtons };
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {Promise<MessageHandlerResult>}
 */
export async function drawMessageTool({
  id,
  type,
  heading,
  content,
  kvps,
  timestamp,
  agentno = 0,
  ...additional
}) {
  const tool_name = kvps?._tool_name || "";

  if (!tool_name) {
    return drawMessageToolSimple({ ...arguments[0] });
  }

  /** @type {{ tool_name: string, kvps: any, handler: Function | undefined }} */
  const extData = {
    tool_name,
    kvps,
    handler: undefined,
  };
  await callJsExtensions("get_tool_message_handler", extData);
  if (typeof extData.handler === "function") {
    try {
      const res = await extData.handler(arguments[0]);
      if (res && (res.element || res instanceof Element)) {
        return res.element ? res : { element: res };
      }
      console.warn(`[messages] get_tool_message_handler for "${tool_name}" returned invalid result; falling back to default.`);
    } catch (err) {
      console.error(`[messages] Error in get_tool_message_handler for "${tool_name}":`, err);
    }
  }
  return drawMessageToolSimple({ ...arguments[0] });
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @param {string} [displayContent]
 * @returns {MessageHandlerResult}
 */
export function drawMessageToolSimple({
  id,
  type,
  heading,
  content,
  kvps,
  timestamp,
  agentno = 0,
  code,
  displayKvps,
  ...additional
}, displayContent = content) {
  const title = cleanStepTitle(heading);
  displayKvps = displayKvps || { ...kvps };
  const headerLabels = [
    kvps?._tool_name && { label: kvps._tool_name, class: "tool-name-badge" },
  ].filter(Boolean);
  const contentText = String(content ?? "");
  const actionButtons = contentText.trim()
    ? [
        createActionButton("detail", "", () =>
          stepDetailStore.showStepDetail(
            buildDetailPayload(arguments[0], { headerLabels }),
          ),
        ),
        createActionButton("copy", "", () => copyToClipboard(contentText)),
        createActionButton("speak", "", () => ttsService.speak(contentText)),
      ].filter(Boolean)
    : [];

  return drawProcessStep({
    id,
    title,
    code: code || "USE",
    classes: undefined,
    kvps: displayKvps,
    content: displayContent,
    // contentClasses: [],
    actionButtons,
    log: arguments[0],
  });
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawMessageMcp({
  id,
  type,
  heading,
  content,
  kvps,
  timestamp,
  agentno = 0,
  ...additional
}) {
  const { tool_name, ...fields } = kvps || {};
  const contentText = String(content ?? "");
  const text = contentText.trim();
  const missingTool = tool_name && /^Tool [^\r\n]+ not found\. Available tools:/.test(text);
  const title = missingTool ? `Tool not found - '${tool_name}'` : cleanStepTitle(heading);
  const firstLines = text.split("\n", 4).join("\n");
  const excerpt = truncateText(
    firstLines.length < text.length ? firstLines.trimEnd() + "\n…" : firstLines,
    320,
  );
  const headerLabels = [
    tool_name && { label: tool_name, class: "tool-name-badge" },
  ].filter(Boolean);
  const actionButtons = text
    ? [
        createActionButton("detail", "", () =>
          stepDetailStore.showStepDetail(
            buildDetailPayload(arguments[0], { headerLabels }),
          ),
        ),
        createActionButton("copy", "", () => copyToClipboard(contentText)),
        createActionButton("speak", "", () => ttsService.speak(contentText)),
      ].filter(Boolean)
    : [];

  return drawProcessStep({
    id,
    title,
    code: "MCP",
    classes: undefined,
    kvps: tool_name && title.includes(`'${tool_name}'`) ? fields : kvps,
    content: missingTool ? "" : excerpt,
    // contentClasses: [],
    actionButtons,
    log: arguments[0],
  });
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawMessageSubagent({
  id,
  type,
  heading,
  content,
  kvps,
  timestamp,
  agentno = 0,
  ...additional
}) {
  const title = cleanStepTitle(heading);
  let displayKvps = { ...kvps };
  const headerLabels = [
    kvps?.tool_name && { label: kvps.tool_name, class: "tool-name-badge" },
  ].filter(Boolean);
  const contentText = String(content ?? "");
  const actionButtons = contentText.trim()
    ? [
        createActionButton("detail", "", () =>
          stepDetailStore.showStepDetail(
            buildDetailPayload(arguments[0], { headerLabels }),
          ),
        ),
        createActionButton("copy", "", () => copyToClipboard(contentText)),
        createActionButton("speak", "", () => ttsService.speak(contentText)),
      ].filter(Boolean)
    : [];

  return drawProcessStep({
    id,
    title,
    code: "SUB",
    classes: undefined,
    kvps: displayKvps,
    content,
    // contentClasses: [],
    actionButtons,
    log: arguments[0],
  });
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawMessageInfo({
  id,
  heading,
  content,
  kvps,
  ...additional
}) {
  const title = cleanStepTitle(heading || content);
  let displayKvps = { ...kvps };
  delete displayKvps.finished;
  const contentText = String(content ?? "");
  const actionButtons = contentText.trim()
    ? [
        createActionButton("copy", "", () => copyToClipboard(contentText)),
        createActionButton("speak", "", () => ttsService.speak(contentText)),
      ].filter(Boolean)
    : [];

  const result = drawProcessStep({
    id,
    title,
    code: "INF",
    classes: undefined,
    kvps: displayKvps,
    content,
    // contentClasses: [],
    actionButtons,
    log: arguments[0],
  });

  // Only the source-authoritative stop marker ends the open run here; the
  // classifier keeps other finished info rows inside their run.
  if (kvps?.finished && TURN_STOP_CONTENT.test(String(content ?? heading ?? ""))) {
    completeLastProcessGroup({ force: true });
  }
  return result;
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawMessageUtil({
  id,
  type,
  heading,
  content,
  kvps,
  timestamp,
  agentno = 0,
  ...additional
}) {
  const title = cleanStepTitle(heading || content);
  const contentText = String(content ?? "");
  const actionButtons = contentText.trim()
    ? [
        createActionButton("copy", "", () => copyToClipboard(contentText)),
        createActionButton("speak", "", () => ttsService.speak(contentText)),
      ].filter(Boolean)
    : [];

  const result = drawProcessStep({
    id,
    title,
    code: "UTL",
    classes: ["message-util"],
    kvps,
    content,
    actionButtons,
    log: arguments[0],
    allowCompletedGroup: false,
  });

  result.dontScroll = !preferencesStore.showUtils;
  return result;
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawMessageHint({
  id,
  type,
  heading,
  content,
  kvps,
  timestamp,
  agentno = 0,
  ...additional
}) {
  const title = getStepTitle(heading, content, type);
  const contentText = String(content ?? "");
  const actionButtons = contentText.trim()
    ? [
        createActionButton("copy", "", () => copyToClipboard(contentText)),
        createActionButton("speak", "", () => ttsService.speak(contentText)),
      ].filter(Boolean)
    : [];

  const element = drawStandaloneMessage({
    id,
    heading: title,
    // statusClass,
    // statusCode: "HNT",
    kvps,
    // type,
    content,
    // timestamp,
    // agentno,
    actionButtons,
  });

  return { element };
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawMessageWarning({
  id,
  type,
  heading,
  content,
  kvps = null,
  ...additional
}) {
  const title = getStepTitle(heading, content, type);
  let displayKvps = { ...kvps };
  const contentText = String(content ?? "");
  const actionButtons = contentText.trim()
    ? [
        createActionButton("copy", "", () => copyToClipboard(contentText)),
        createActionButton("speak", "", () => ttsService.speak(contentText)),
      ].filter(Boolean)
    : [];

  // Keep replayed warnings in their classified process group.
  if (
    arguments[0][PROCESS_GROUP_RENDER_INFO] ||
    getLastProcessGroup(false)
  ) {
    return drawProcessStep({
      id,
      title,
      code: "WRN",
      // classes: null,
      kvps: displayKvps,
      content,
      // contentClasses: [],
      actionButtons,
      log: arguments[0],
    });
  }

  // if no process group is running, draw as standalone
  const element = drawStandaloneMessage({
    id,
    heading: title,
    content,
    position: "mid",
    containerClasses: ["ai-container", "center-container"],
    mainClass: "message-warning",
    kvps: displayKvps,
    actionButtons,
  });

  return { element };
}

/**
 * @param {MessageHandlerArgs & Record<string, any>} param0
 * @returns {MessageHandlerResult}
 */
export function drawMessageError({
  id,
  type,
  heading,
  content,
  kvps = null,
  ...additional
}) {
  const contentText = String(content ?? "");
  let title = getStepTitle(heading, content, type);
  let displayKvps = { ...kvps };

  const actionButtons = [];
  actionButtons.push(
    createActionButton("detail", "", () =>
      stepDetailStore.showStepDetail(
        buildDetailPayload(arguments[0], { headerLabels: [] }),
      ),
    ),
  );
  if (contentText.trim()) {
    actionButtons.push(
      createActionButton("copy", "", () => copyToClipboard(contentText)),
    );
  }

  const element = drawStandaloneMessage({
    id,
    heading: title,
    content: contentText,
    position: "mid",
    containerClasses: ["ai-container", "center-container"],
    mainClass: "message-error",
    kvps: displayKvps,
    actionButtons,
  });

  return { element };
}

function drawKvpsIncremental(container, kvps) {
  // existing KVPS table
  let table = container.querySelector(".msg-kvps");
  if (kvps) {
    // create table if not found
    if (!table) {
      table = document.createElement("table");
      table.classList.add("msg-kvps");
      container.insertBefore(table, container.firstChild);
    }

    // Get all current rows for comparison
    let existingRows = table.querySelectorAll(".kvps-row");
    // Always drop the raw `reasoning` key here. drawMessageAgent already promotes
    // it into a labelled "Reasoning" displayKvp while the turn is live, and that
    // promoted entry is what should render. (An earlier filter referenced an
    // out-of-scope `value`, which threw ReferenceError in this ES module and broke
    // every kvps render.)
    const kvpEntries = Object.entries(kvps).filter(
      ([key]) => key !== "reasoning",
    );

    // Update or create rows as needed
    kvpEntries.forEach(([key, value], index) => {
      let row = existingRows[index];

      if (!row) {
        // Create new row if it doesn't exist
        row = table.insertRow();
        row.classList.add("kvps-row");
      }

      // Update row classes. The reasoning row is tagged so the turn-end cleanup
      // can remove exactly it instead of rebuilding the whole window (a full
      // rebuild on a 895-row chat re-parses ~890 KB of markdown).
      row.className = "kvps-row";
      const isReasoningRow = String(key).startsWith("icon://psychology[");
      if (isReasoningRow) row.dataset.liveReasoning = "1";
      else delete row.dataset.liveReasoning;

      // Handle key cell
      let th = row.querySelector(".kvps-key");
      if (!th) {
        th = row.insertCell(0);
        th.classList.add("kvps-key");
      }
      const convertedKey = convertIcons(String(key), "");
      if (convertedKey !== String(key)) {
        th.innerHTML = convertedKey;
      } else {
        th.textContent = convertToTitleCase(key);
      }

      // Handle value cell
      let td = row.cells[1];
      if (!td) {
        td = row.insertCell(1);
        td.classList.add("kvps-val");
      }

      // reapply scroll position or autoscroll
      // no inner scrolling for kvps anymore
      // const scroller = new Scroller(td);

      // Clear and rebuild content (for now - could be optimized further)
      td.innerHTML = "";

      if (Array.isArray(value)) {
        for (const item of value) {
          addValue(item, td);
        }
      } else {
        addValue(value, td);
      }

      // reapply scroll position or autoscroll
      // scroller.reApplyScroll();
    });

    // Remove extra rows if we have fewer kvps now
    while (existingRows.length > kvpEntries.length) {
      const lastRow = existingRows[existingRows.length - 1];
      lastRow.remove();
      existingRows = table.querySelectorAll(".kvps-row");
    }

    function addValue(value, tdiv) {
      if (typeof value === "object") value = JSON.stringify(value, null, 2);

      if (typeof value === "string" && value.startsWith("img://")) {
        const imgElement = document.createElement("img");
        imgElement.classList.add("kvps-img");
        imgElement.src = value.replace("img://", "/api/image_get?path=");
        imgElement.alt = "Image Attachment";
        tdiv.appendChild(imgElement);

        // Add click handler and cursor change
        imgElement.style.cursor = "pointer";
        imgElement.addEventListener("click", () => {
          imageViewerStore.open(imgElement.src, { refreshInterval: 1000 });
        });
      } else {
        const span = document.createElement("p");
        span.innerHTML = convertHTML(value);
        tdiv.appendChild(span);
      }
    }
  } else {
    // Remove table if kvps is null/empty
    if (table) table.remove();
    return null;
  }
  return table;
}

function convertToTitleCase(str) {
  return str
    .replace(/_/g, " ") // Replace underscores with spaces
    .toLowerCase() // Convert the entire string to lowercase
    .replace(/\b\w/g, function (match) {
      return match.toUpperCase(); // Capitalize the first letter of each word
    });
}

function convertImageTags(content) {
  // Regular expression to match <image> tags and extract base64 content
  const imageTagRegex = /<image>(.*?)<\/image>/g;

  // Replace <image> tags with <img> tags with base64 source
  const updatedContent = content.replace(
    imageTagRegex,
    (match, base64Content) => {
      return `<img src="data:image/jpeg;base64,${base64Content}" alt="Image Attachment" style="max-width: 250px !important;"/>`;
    },
  );

  return updatedContent;
}

function convertHTML(str) {
  if (typeof str !== "string") str = JSON.stringify(str, null, 2);

  let result = escapeHTML(str);
  result = convertImageTags(result);
  result = convertPathsToLinks(result);
  return result;
}

function convertLatexDelimiters(content) {
  return content.replace(
    /(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)|\\\[([\s\S]*?)\\\]|\\\(([\s\S]*?)\\\)|\$\$([\s\S]*?)\$\$/g,
    (match, code, display, inline, dollars) => {
      if (code) return code;
      const tex = display ?? inline ?? dollars;
      const displayAttribute =
        display !== undefined || dollars !== undefined
          ? ' data-display="true"'
          : "";
      const encodedTex = Array.from(
        tex.trim(),
        (char) => `&#${char.codePointAt(0)};`,
      ).join("");
      return `<latex${displayAttribute}>${encodedTex}</latex>`;
    },
  );
}

// KaTeX loads after first paint (js/vendor-lazy.js); queue renders that arrive
// before it is available instead of throwing on restored chats with math.
function whenKatexReady(callback) {
  if (globalThis.katex && globalThis.renderMathInElement) {
    callback();
    return;
  }
  let done = false;
  let timer = null;
  const run = () => {
    if (done) return;
    if (!globalThis.katex || !globalThis.renderMathInElement) return;
    done = true;
    if (timer !== null) clearTimeout(timer);
    globalThis.removeEventListener("a0-vendor-ready", run);
    callback();
  };
  globalThis.addEventListener("a0-vendor-ready", run);
  timer = globalThis.setTimeout(run, 3000);
}

function renderLatexElements(container) {
  whenKatexReady(() => {
    container.querySelectorAll("latex").forEach((element) => {
      globalThis.katex.render(element.textContent, element, {
        displayMode: element.dataset.display === "true",
        throwOnError: false,
      });
    });
  });
}

function convertImgFilePaths(str) {
  return str.replace(/img:\/\//g, "/api/image_get?path=");
}

function convertFilePaths(str) {
  return str.replace(/file:\/\//g, "/api/download_work_dir_file?path=");
}

function escapeHTML(str) {
  const escapeChars = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    "'": "&#39;",
    '"': "&quot;",
  };
  return str.replace(/[&<>'"]/g, (char) => escapeChars[char]);
}

function convertPathsToLinks(str) {
  function generateLinks(match, path) {
    // Windows drive paths (C:\... or C:/...) keep the drive and their separator.
    const isWin = /^[A-Za-z]:[\\/]/.test(path);
    const sep = isWin ? path[2] : "/";
    const parts = path.split(/[\\/]/);
    if (!isWin && !parts[0]) parts.shift(); // drop empty element left of first "
    let conc = isWin ? parts.shift() || "" : "";
    let html = isWin ? conc : "";
    for (const part of parts) {
      conc += sep + part;
      html += `${sep}<a href="#" class="path-link" data-path="${conc}" onclick="event.preventDefault(); openFileLink(this.dataset.path);">${part}</a>`;
    }
    return html;
  }

  const prefix = `(?:^|[> \`'"\\n]|&#39;|&quot;)`;
  const pathPart = `[a-zA-Z0-9_.~@%+=,()\\-]+(?: [a-zA-Z0-9_.~@%+=,()\\-]+)*`;
  const spacedFilePath = `\\/(?:${pathPart}\\/)*${pathPart}\\.[a-zA-Z0-9]{1,12}`;
  const folder = `[a-zA-Z0-9_\\/.\\-]`;
  const file = `[a-zA-Z0-9_\\-\\/]`;
  const simplePath = `\\/${folder}*${file}(?<!\\.)`;
  // Windows drive paths: C:\dir\file.ext, "C:\dir\my file.txt", C:\dir, and
  // the forward-slash spelling Windows also accepts (C:/dir/file.ext).
  const winSpaced = `[A-Za-z]:[\\\\/](?:${pathPart}[\\\\/])*${pathPart}\\.[a-zA-Z0-9]{1,12}`;
  const winPlain = `[A-Za-z]:[\\\\/][^\\s<>"']*[^\\s<>"'.,;:!?)]`;
  const suffix = `(?=$|[\\s.,;:!?\\)\\]\\}]|&#39;|&quot;)`;
  const pathRegex = new RegExp(
    `(?<=${prefix})(?:file:\\/\\/|\\/api\\/download_work_dir_file\\?path=)?(${spacedFilePath}|${winSpaced}|${winPlain}|${simplePath})${suffix}`,
    "g",
  );

  // Preserve existing links and code blocks as well as HTML attributes.
  const tagRegex = /(<a\b[^>]*>[\s\S]*?<\/a>|<pre\b[^>]*>[\s\S]*?<\/pre>|<(?:[^<>"']+|"[^"]*"|'[^']*')*>)/gi;

  return str
    .split(tagRegex) // keep tags & text separate
    .map((chunk) => {
      // if it *starts* with '<', it's a tag -> leave untouched
      if (chunk.startsWith("<")) return chunk;
      // otherwise run your link-generation
      return chunk.replace(pathRegex, generateLinks);
    })
    .join("");
}

// markdown render helpers //

// wraps an element with a container div
const wrapElement = (el, className) => {
  const wrapper = document.createElement("div");
  wrapper.className = className;
  el.parentNode.insertBefore(wrapper, el);
  wrapper.appendChild(el);
  return wrapper;
};

// data extractors
const extractTableTSV = (table) =>
  [...table.rows]
    .map((row) =>
      [...row.cells]
        .map((cell) =>
          cell.textContent.replace(/\t/g, "  ").replace(/\n/g, " "),
        )
        .join("\t"),
    )
    .join("\n");

function adjustMarkdownRender(element) {
  // find all tables in the element
  const tables = element.querySelectorAll("table");
  tables.forEach((el) => {
    // Same reuse rule as code blocks: never wrap an already-wrapped table.
    const existingWrap = el.closest(".markdown-block-wrap");
    const outerWrapper =
      existingWrap ||
      wrapElement(wrapElement(el, "message-markdown-table-wrap"), "markdown-block-wrap");
    outerWrapper
      .querySelectorAll(":scope > .step-action-buttons")
      .forEach((node) => node.remove());
    const actionsDiv = document.createElement("div");
    actionsDiv.className = "step-action-buttons";
    actionsDiv.appendChild(
      createActionButton("copy", "", () =>
        copyToClipboard(extractTableTSV(el)),
      ),
    );
    outerWrapper.appendChild(actionsDiv);
  });

  // find all code blocks
  const codeElements = element.querySelectorAll("pre > code");
  codeElements.forEach((code) => {
    const pre = code.parentNode;
    // REUSE an existing wrap. `applyMarkdown` runs on every streaming update, and
    // `wrapElement` always creates a NEW div: wrapping again re-parented the <pre>
    // out of its old wrap and left the old `.markdown-block-wrap` (with its button)
    // orphaned in the tree. That orphan is what intercepts clicks, so the copy
    // button under a block belonged to earlier content. Measured before the fix:
    // block0 buttons=4 (three copying the whole response or a message id),
    // block1 buttons=1, and `pre` count 3 for 2 blocks.
    const existingWrap = pre.closest(".markdown-block-wrap");
    const outerWrapper =
      existingWrap ||
      wrapElement(wrapElement(pre, "code-block-wrapper"), "markdown-block-wrap");
    outerWrapper
      .querySelectorAll(":scope > .step-action-buttons")
      .forEach((node) => node.remove());
    const actionsDiv = document.createElement("div");
    actionsDiv.className = "step-action-buttons";
    actionsDiv.appendChild(
      createActionButton("copy", "", () => copyToClipboard(code.textContent)),
    );
    outerWrapper.appendChild(actionsDiv);
  });

  // find all images
  const images = element.querySelectorAll("img");

  // wrap each image in <a>
  images.forEach((img) => {
    if (img.parentNode?.tagName === "A") return;
    const link = document.createElement("a");
    link.className = "message-markdown-image-wrap";
    link.href = img.src;
    img.parentNode.insertBefore(link, img);
    link.appendChild(img);
    link.onclick = (e) => (
      e.preventDefault(),
      imageViewerStore.open(img.src, { name: img.alt || "Image" })
    );
  });
}

/**
 * Create a new collapsible process group
 */
function createProcessGroup(id, renderInfo = null) {
  const groupId = `process-group-${id}`;
  const group = document.createElement("div");
  group.id = groupId;
  group.classList.add("process-group");
  group.setAttribute("data-group-id", groupId);

  // Determine initial expansion state from current detail mode
  const initiallyExpanded = preferencesStore.detailMode !== "collapsed";
  if (initiallyExpanded) {
    group.classList.add("expanded");
  }

  // The header is a compact DISCLOSURE only. It carries no run/response status:
  // exactly one turn status lives next to the user row, and embedding a second
  // GEN/END/metrics header here is what duplicated the status.
  const contentId = `process-group-content-${id}`;
  const header = document.createElement("div");
  header.classList.add("process-group-header", "process-group-disclosure");
  header.setAttribute("role", "button");
  header.setAttribute("tabindex", "0");
  header.setAttribute("aria-expanded", String(initiallyExpanded));
  header.setAttribute("aria-controls", contentId);
  header.setAttribute("aria-label", "Show process steps");
  // Every run is a tight arrow-only disclosure: the caret is the only visible
  // control and accessibility comes from the aria-label.
  header.classList.add("process-group-disclosure-compact");
  header.innerHTML = `
    <span class="expand-icon" aria-hidden="true"></span>
  `;

  group.appendChild(header);

  // Create content container
  const content = document.createElement("div");
  content.classList.add("process-group-content");
  content.id = contentId;

  // Create steps container
  const steps = document.createElement("div");
  steps.classList.add("process-steps");
  content.appendChild(steps);

  group.appendChild(content);

  const syncDisclosure = () => {
    const expanded = group.classList.contains("expanded");
    header.setAttribute("aria-expanded", String(expanded));
    // `inert` keeps the collapsed step list out of the tab order and the
    // accessibility tree without removing the DOM extensions rely on.
    content.inert = !expanded;
  };

  group.__setExpanded = (expanded) => {
    const nextExpanded = Boolean(expanded);
    group.classList.toggle("expanded", nextExpanded);
    syncDisclosure();
    const steps = group.querySelectorAll(".process-step");
    if (nextExpanded) {
      steps.forEach((step) => {
        if (
          step.classList.contains("expanded") &&
          !step.querySelector(".process-step-detail-scroll")
        ) {
          void materializeProcessStepDetail(step);
        }
      });
    } else {
      steps.forEach((step) =>
        discardProcessStepDetail(step, { force: true }),
      );
    }
  };

  const toggleDisclosure = () => {
    group.__setExpanded(!group.classList.contains("expanded"));
  };
  // Plugin action buttons live inside the header; they must not toggle it.
  header.addEventListener("click", (event) => {
    if (event.target?.closest?.(".process-group-actions")) return;
    toggleDisclosure();
  });
  header.addEventListener("keydown", (event) => {
    if (event.target !== header) return;
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    toggleDisclosure();
  });
  syncDisclosure();

  return group;
}

/**
 * Create or get nested container within a parent step
 */
function getNestedContainer(parentStep) {
  let nestedContainer = parentStep.querySelector(".process-nested-container");

  if (!nestedContainer) {
    // Create new container
    nestedContainer = document.createElement("div");
    nestedContainer.classList.add("process-nested-container");

    // Create inner wrapper for animation support
    const innerWrapper = document.createElement("div");
    innerWrapper.classList.add("process-nested-inner");
    nestedContainer.appendChild(innerWrapper);

    parentStep.appendChild(nestedContainer);
    parentStep.classList.add("has-nested-steps");
  }

  // Return the inner wrapper for appending steps
  const innerWrapper = nestedContainer.querySelector(".process-nested-inner");
  return innerWrapper || nestedContainer; // Fallback to container if wrapper missing
}

/**
 * Schedule a step to collapse after a delay
 * Automatically handles cancellation on click and reset on hover
 */
function scheduleStepCollapse(
  stepElement,
  delayMs = STEP_COLLAPSE_DELAY.other,
) {
  // skip if any existing timeout for this step
  if (stepElement.hasAttribute("data-collapse-timeout-id")) return;
  // skip already collapsed steps
  if (!stepElement.classList.contains("expanded")) return;

  // Never collapse a step the reader has scrolled up into: it is very likely
  // above the viewport, and its detail is discarded (not just hidden), so native
  // anchoring can compensate the shift but not the content the reader lost.
  // Resume on the next schedule instead.
  if (_messageWindowPinnedUp) return;
  if (stepIsAboveViewport(stepElement)) return;

  // Schedule the collapse
  const timeoutId = setTimeout(() => {
    stepElement.removeAttribute("data-collapse-timeout-id");
    delete stepElement.dataset.collapseDeadline;

    if (stepElement.dataset.clicked === "true") {
      console.log(`Skip clicked collapse: ${stepElement.id}`);
      return;
    }

    if (stepElement.matches(":hover")) {
      console.log(`Delay hover collapse: ${stepElement.id}`);
      scheduleStepCollapse(stepElement, STEP_COLLAPSE_HOVER_DELAY_MS);
      return;
    }

    console.log(`Collapse step: ${stepElement.id}`);
    toggleStepCollapse(stepElement, false);
  }, delayMs);

  stepElement.setAttribute("data-collapse-timeout-id", String(timeoutId));
  stepElement.dataset.collapseDeadline = String(Date.now() + delayMs);
}

function setupProcessStepHandlers(stepElement, stepHeader) {
  if (!stepElement.hasAttribute("data-step-handlers")) {
    stepElement.setAttribute("data-step-handlers", "true");

    stepElement.addEventListener(
      "click",
      function handler() {
        stepElement.dataset.clicked = "true";
        console.log(`Step clicked: ${stepElement.id}`);
      },
      { once: true },
    );
  }

  if (stepHeader && !stepHeader.hasAttribute("data-expand-handler")) {
    stepHeader.setAttribute("data-expand-handler", "true");
    stepHeader.addEventListener("click", (e) => {
      e.stopPropagation();
      cancelStepCollapse(stepElement);
      stepElement.dataset.clicked = "true";
      toggleStepCollapse(stepElement);
    });
  }
}

/**
 * Cancel a scheduled collapse for a step
 */
function cancelStepCollapse(stepElement) {
  const timeoutIdStr = stepElement.getAttribute("data-collapse-timeout-id");
  if (!timeoutIdStr) return;
  const timeoutId = Number(timeoutIdStr);
  if (!Number.isNaN(timeoutId)) clearTimeout(timeoutId);
  stepElement.removeAttribute("data-collapse-timeout-id");
  delete stepElement.dataset.collapseDeadline;
}

/**
 * Find parent delegation step for nested agents (DOM-first, reverse scan).
 */
function findParentDelegationStep(group, agentno) {
  if (!group || !agentno || agentno <= 0) return null;
  const steps = group.querySelectorAll(".process-step");
  for (let i = steps.length - 1; i >= 0; i -= 1) {
    const step = steps[i];
    const stepAgent = Number(step.getAttribute("data-agent-number"));
    if (
      stepAgent === agentno - 1 &&
      step.getAttribute("data-log-type") === "subagent" // map to the last tool call of superior agent
    ) {
      return step;
    }
  }
  return null;
}

/**
 * Get a concise title for a process step
 */
function getStepTitle(heading, content, type) {
  // Try to get a meaningful title from heading or kvps
  if (heading && heading.trim()) {
    return cleanStepTitle(heading, 60);
  }

  if (content && content.trim()) {
    return cleanStepTitle(content, 60);
  }

  // Fallback: capitalize type (backend is source of truth)
  return type
    ? type.charAt(0).toUpperCase() + type.slice(1).replace(/_/g, " ")
    : "Process";
}

/**
 * Convert icon://name[Optional Tooltip] into a material icon span.
 * Tooltip supports escaped brackets inside, e.g. [Tooltip of \[brackets\]].
 */
export function convertIcons(html, classes = "") {
  if (html == null) return "";

  return String(html).replace(
    /icon:\/\/([a-zA-Z0-9_]+)(\[(?:\\.|[^\]])*\])?/g,
    (match, iconName, tooltipBlock) => {
      if (!tooltipBlock) {
        return `<x-icon class="icon ${classes}" name="${iconName}"></x-icon>`;
      }

      const tooltipRaw = tooltipBlock
        .slice(1, -1)
        .replace(/\\\[/g, "[")
        .replace(/\\\]/g, "]")
        .replace(/\\\\/g, "\\");

      const tooltip = escapeHTML(tooltipRaw);

      return `<x-icon class="icon ${classes}" title="${tooltip}" data-bs-placement="top" data-bs-trigger="hover" name="${iconName}"></x-icon>`;
    },
  );
}

/**
 * Clean step title by removing icon:// prefixes and status phrases
 * Preserves agent markers (A1:, A2:, etc.) so users can see which subordinate agent is executing
 */
export function cleanStepTitle(text, maxLength = 100) {
  if (!text) return "";
  let cleaned = String(text)
    .replace(/icon:\/\/[a-zA-Z0-9_]+(\[(?:\\.|[^\]])*\])?\s*/g, "")
    .replace(/\s+/g, " ")
    .trim();
  return truncateText(cleaned, maxLength);
}

/**
 * Update process group header with step count, status, and metrics
 */
function updateProcessGroupHeader(group) {
  if (_deferredGroupHeaders) {
    _deferredGroupHeaders.add(group);
    return;
  }
  const header = group?.querySelector?.(".process-group-header");
  if (!header) return;
  const expanded = group.classList.contains("expanded");
  header.setAttribute("aria-expanded", String(expanded));
  const content = group.querySelector(":scope > .process-group-content");
  // Keep the collapsed step list out of the tab order and the a11y tree. The
  // DOM stays intact for extension hooks and deferred materialization.
  if (content) content.inert = !expanded;
}

function isProcessGroupComplete(group) {
  // A run that is not part of the newest turn is settled history. The classifier
  // stamps `turnCurrent` from the full log, so a historical run never becomes
  // "current" just because it is the last DOM node after a page shift.
  if (group?.dataset?.turnCurrent === "0") return true;
  return group?.hasAttribute?.("data-group-complete") === true;
}

/**
 * Repaint the transcript header for the current turn state.
 *
 * `isProcessGroupComplete` refuses to render END while a turn is live, but
 * `updateProcessGroupHeader` only runs when a step is drawn. The turn-end
 * transition therefore arrives with no step to trigger the repaint, so the header
 * kept the last step's badge and never showed its final END + duration.
 */
/**
 * Re-render answer rows still flagged as streaming after their turn ended.
 *
 * A response row's `finished: true` is delivered as a SAME-`no` update push. When
 * that push is lost (dropped socket frame, a poll the browser skipped, a tab
 * returned to after the turn) the row keeps `data-streaming='1'` and the answer
 * shows raw `pre-wrap` text until a reload. Called ONLY on the turn-end
 * transition, so a live turn keeps streaming text and never flickers into
 * markdown and back.
 */
export function healStaleStreamingRows() {
  const history = getChatHistoryEl();
  if (!history) return;
  const rows = history.querySelectorAll(".msg-content[data-streaming='1']");
  if (!rows.length) return;
  for (const node of rows) {
    const container = node.closest(".message-container");
    const text = node.textContent || "";
    // Only a non-empty answer is worth re-rendering: an empty one is a step
    // placeholder, and swap-rendering it would just flash a blank bubble.
    if (!text.trim()) continue;
    const body = node.parentElement;
    if (body) {
      renderStandaloneMessageContent({
        bodyDiv: body,
        content: text,
        kvps: null,
        contentClasses: [],
        markdown: true,
        latex: true,
        smoothStream: false,
        streaming: false,
      });
    }
  }
}

/**
 * Repaint the transcript header for the current turn state.
 *
 * `isProcessGroupComplete` refuses to render END while a turn is live, but the
 * header only updates when a step is drawn. The turn-end transition arrives with
 * no step to trigger the repaint, so the group kept the last step's badge and
 * never showed its final END + duration.
 */
export function refreshProcessGroupCompletion() {
  const group = getLastProcessGroup();
  if (group) updateProcessGroupHeader(group);
  // The turn-end transition arrives with no step to repaint the status row.
  updateTurnStatuses(getChatHistoryEl());
}

// manually complete last process group
export function completeLastProcessGroup(_options = {}) {
  const group = getLastProcessGroup();
  if (!group || isProcessGroupComplete(group)) return;
  group.setAttribute("data-group-complete", "true");
  group
    .querySelectorAll(".step-title.shiny-text")
    .forEach((element) => element.classList.remove("shiny-text"));
  updateProcessGroupHeader(group);
  if (hasJsExtensions("process_group_rendered")) {
    const previous = _pluginGroupCompletion.get(group);
    _pluginGroupCompletion.set(group, true);
    if (previous !== true) {
      void callJsExtensions("process_group_rendered", {
        group, header: group.querySelector(".process-group-header"),
        message: null, complete: true, event: "completed",
      });
    }
  }
}

function getStepProcessGroup(step) {
  return step?.closest(".process-group");
}

/**
 * Truncate text to a maximum length
 */
function truncateText(text, maxLength) {
  if (!text) return "";
  text = String(text).trim();
  if (text.length <= maxLength) return text;
  return text.substring(0, maxLength - 3) + "...";
}

// gets or creates a child DOM element
/**
 * @param {Element} parent
 * @param {string} selector
 * @param {string} tagName
 * @param {...string} classNames
 * @returns {HTMLElement}
 */
function ensureChild(parent, selector, tagName, ...classNames) {
  /** @type {HTMLElement | null} */
  let el = /** @type {any} */ (parent.querySelector(selector));
  if (!el) {
    el = document.createElement(tagName);
    if (classNames.length) el.classList.add(...classNames);
    parent.appendChild(el);
  }
  return el;
}

// Setup collapsible message with expand button and action buttons
function setupCollapsible(
  messageDiv,
  containerSelector,
  initialExpanded,
  actionButtons = [],
  contentSelector = ":scope > .message-body",
) {
  messageDiv.classList.add("message-collapsible");
  messageDiv
    .querySelectorAll(":scope > .message-collapse-content")
    .forEach((element) => element.classList.remove("message-collapse-content"));
  const collapseContent = messageDiv.querySelector(contentSelector);
  collapseContent?.classList.add("message-collapse-content");
  const initialState =
    Boolean(initialExpanded) && !messageDiv.classList.contains("lazy-content");
  messageDiv.classList.toggle("expanded", initialState);

  const container = ensureChild(
    messageDiv,
    containerSelector,
    "div",
    "step-action-buttons",
  );
  const btn = ensureChild(container, ".expand-btn", "button", "expand-btn");
  const syncBtn = () => {
    const exp = messageDiv.classList.contains("expanded");
    btn.textContent = exp ? "Show less" : "Show more";
    btn.classList.toggle("show-less-btn", exp);
    btn.classList.toggle("show-more-btn", !exp);
  };
  const setExpanded = (expanded) => {
    const nextExpanded = Boolean(expanded);
    messageDiv.classList.toggle("expanded", nextExpanded);
    messageDiv.__renderLazyContent?.(nextExpanded);
    syncBtn();
    if (!nextExpanded) {
      if (collapseContent) collapseContent.scrollTop = 0;
    }
  };
  messageDiv.__setExpanded = setExpanded;
  setExpanded(initialState);
  // Only a real click records user intent. `setExpanded` also runs for the
  // initial and push-driven states, and treating those as intent would pin an
  // answer open across the finished push.
  btn.onclick = () => {
    const next = !messageDiv.classList.contains("expanded");
    messageDiv.dataset.userExpanded = String(next);
    setExpanded(next);
  };

  syncActionButtons(container, actionButtons);

  const refreshOverflow = () => {
    const hasOverflow = measureMessageCollapseOverflow(collapseContent, {
      expanded: messageDiv.classList.contains("expanded"),
      lazy: messageDiv.classList.contains("lazy-content"),
    });
    if (hasOverflow === null) return false;
    messageDiv.classList.toggle("has-overflow", hasOverflow);
    return true;
  };
  messageDiv.__refreshCollapseOverflow = refreshOverflow;

  // Detect overflow after render. Window replays are measured again after the
  // staged DOM has moved into the live, correctly sized chat history.
  requestAnimationFrame(() => {
    if (messageDiv.__refreshCollapseOverflow === refreshOverflow) {
      refreshOverflow();
    }
  });
}

function refreshCollapsibleMessageOverflow(root) {
  if (!root) return;
  const messages = root.matches?.(".message-collapsible")
    ? [root]
    : root.querySelectorAll?.(".message-collapsible") || [];
  messages.forEach((message) => {
    if (typeof message.__refreshCollapseOverflow === "function") {
      message.__refreshCollapseOverflow();
    }
  });
}

// returns true if this is the initial render of a chat eg. when reloading window, switching chat or catching up after a break
// returns false when already in a rendered chat and adding messages regurarly
function isMassRender() {
  return _massRender;
}

// smooth fade in animation for new chunks when streaming
// Streaming updates replace DOM nodes, which kills an active text selection.
// Defer those updates until the user's selection is released.
const _pendingContentRenders = new Map();
let _selectionWatcherBound = false;

function hasSelectionInside(element) {
  const selection = document.getSelection?.();
  if (!selection || selection.isCollapsed || selection.rangeCount === 0) return false;
  const range = selection.getRangeAt(0);
  return (
    element.contains(range.startContainer) || element.contains(range.endContainer)
  );
}

function flushPendingContentRenders() {
  for (const [element, render] of [..._pendingContentRenders]) {
    if (!element.isConnected) {
      _pendingContentRenders.delete(element);
      continue;
    }
    if (hasSelectionInside(element)) continue;
    _pendingContentRenders.delete(element);
    try {
      render();
    } catch (_e) {
      /* ignore */
    }
  }
}

function queueContentRender(element, render) {
  _pendingContentRenders.set(element, render);
  if (_selectionWatcherBound) return;
  _selectionWatcherBound = true;
  document.addEventListener("selectionchange", flushPendingContentRenders, true);
  document.addEventListener("pointerup", flushPendingContentRenders, true);
  document.addEventListener("keyup", flushPendingContentRenders, true);
}

function smoothRender(element, newContent, delay = 90) {
  // 350 ms was the visible "chunkiness": every stream push only set the pending
  // HTML and one repaint per element happened per 350 ms window. With layer reuse
  // (below) a repaint is cheap, so paint close to the push cadence instead.
  // skip on mass render
  if (isMassRender()) {
    element.innerHTML = newContent;
    return;
  }

  element.dataset.smoothPendingHtml = newContent;

  if (element.dataset.smoothTimeoutId) return;

  const timeoutId = window.setTimeout(() => {
    const pending = element.dataset.smoothPendingHtml || "";
    delete element.dataset.smoothPendingHtml;
    delete element.dataset.smoothTimeoutId;

    const existing = element.querySelector(
      ":scope > div.smooth-render-visible",
    );
    if (existing) {
      // Streaming: reuse the visible layer instead of cross-fading a new one.
      // One DOM layer per chunk meant ~40 layers/second and a stutter; the fade
      // is only worth it when the text settles, not on every token batch.
      const now = performance.now();
      const last = Number(element.dataset.smoothLastPaint || 0);
      const settled = now - last > 900;
      element.dataset.smoothLastPaint = String(now);
      if (settled) {
        existing.classList.remove("smooth-render-visible");
        existing.classList.add("smooth-render-invisible");
        existing.addEventListener("animationend", () => existing.remove(), {
          once: true,
        });
      } else {
        existing.innerHTML = pending;
        element.style.height = `${existing.scrollHeight}px`;
        return;
      }
    }

    const nextLayer = document.createElement("div");
    nextLayer.className = "smooth-render-visible";
    nextLayer.innerHTML = pending;
    element.appendChild(nextLayer);

    // Keep container height stable while layers are absolute
    element.style.height = `${nextLayer.scrollHeight}px`;
  }, delay);

  element.dataset.smoothTimeoutId = String(timeoutId);
}
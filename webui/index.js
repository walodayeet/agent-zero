import * as msgs from "/js/messages.js";
import {
  clearActiveTurnSummary,
  setActiveTurnSummary,
} from "/js/message-window.js";
import * as api from "/js/api.js";
import { callJsExtensions } from "/js/extensions.js";
import * as css from "/js/css.js";
import { sleep } from "/js/sleep.js";
import { ttsService } from "/js/tts-service.js";
import { store as attachmentsStore } from "/components/chat/attachments/attachmentsStore.js";
import { store as notificationStore } from "/components/notifications/notification-store.js";
import { store as preferencesStore } from "/components/sidebar/bottom/preferences/preferences-store.js";
import { store as inputStore } from "/components/chat/input/input-store.js";
import { store as chatsStore } from "/components/sidebar/chats/chats-store.js";
import { store as tasksStore } from "/plugins/_scheduler/webui/sidebar/tasks-store.js";
import { store as chatTopStore } from "/components/chat/top-section/chat-top-store.js";
import { store as _tooltipsStore } from "/components/tooltips/tooltip-store.js";
import { store as messageQueueStore } from "/components/chat/message-queue/message-queue-store.js";
import { store as syncStore } from "/components/sync/sync-store.js"
import { store as welcomeStore } from "/components/welcome/welcome-store.js";
import { store as modelGateStore } from "/components/chat/model-gate-store.js";
import { getUserHour12, getUserTimezone } from "/js/time-utils.js";
import { createThreeBubbleLoader } from "/js/loading-indicators.js";

globalThis.fetchApi = api.fetchApi; // TODO - backward compatibility for non-modular scripts, remove once refactored to alpine

// Declare variables for DOM elements, they will be assigned on DOMContentLoaded
let leftPanel,
  rightPanel,
  container,
  chatInput,
  sendButton,
  inputSection,
  statusSection,
  progressBar,
  autoScrollSwitch,
  timeDate;

let autoScroll = true;
let context = null;
let loadingContext = null;
let chatLoadingSplashVisible = false;
let chatLoadingSplashTimer = null;
globalThis.resetCounter = 0; // Used by stores and getChatBasedId
let skipOneSpeech = false;
const CHAT_LOADING_SPLASH_DELAY_MS = 300;

function syncChatLoadingSplash() {
  const splash = document.getElementById("chat-loading-splash");
  if (!splash) return;
  if (!splash.querySelector(":scope > .three-bubble-loader")) {
    splash.prepend(createThreeBubbleLoader({ active: true }));
  }
  splash.hidden = !chatLoadingSplashVisible;
}

function beginChatLoading(id) {
  if (chatLoadingSplashTimer) {
    clearTimeout(chatLoadingSplashTimer);
    chatLoadingSplashTimer = null;
  }
  loadingContext = id || null;
  chatLoadingSplashVisible = false;
  syncChatLoadingSplash();

  if (loadingContext !== null) {
    const expectedContext = loadingContext;
    chatLoadingSplashTimer = setTimeout(() => {
      chatLoadingSplashTimer = null;
      if (loadingContext !== expectedContext) return;
      chatLoadingSplashVisible = true;
      syncChatLoadingSplash();
    }, CHAT_LOADING_SPLASH_DELAY_MS);
  }
}

function finishChatLoading(id) {
  if (loadingContext === null || id !== loadingContext) return;
  if (chatLoadingSplashTimer) {
    clearTimeout(chatLoadingSplashTimer);
    chatLoadingSplashTimer = null;
  }
  loadingContext = null;
  chatLoadingSplashVisible = false;
  syncChatLoadingSplash();
}

// Sidebar toggle logic is now handled by sidebar-store.js

/**
 * Legacy attachment duplicate notice gate.
 *
 * Only a regular send endpoint's successful 200 response that explicitly says
 * the message is a duplicate AND that attachment verification was unavailable
 * (no stored fingerprint to compare) warrants the informational notice. A 409
 * conflict, a same-fingerprint duplicate, a text-only duplicate, or a failed
 * send never qualifies.
 */
export function isLegacyAttachmentDuplicateNotice(response, data) {
  // Backend contract: the regular send endpoint returns HTTP 200 with exactly
  // `attachment_verification_unavailable: true` for a duplicate whose stored
  // message has no attachment fingerprint. That flag alone identifies this case;
  // no English-message or duplicate-boolean test is allowed.
  return Boolean(
    response &&
    response.ok === true &&
    Number(response.status) === 200 &&
    data &&
    data.attachment_verification_unavailable === true
  );
}

export async function sendMessage(options = {}) {
  // Rapid clicks or Enter presses must not issue duplicate sends while the first
  // is still in flight; the flag is cleared in `finally` below.
  if (sendMessage.inFlight) return false;
  sendMessage.inFlight = true;
  try {
    const hasProvidedMessage = Object.prototype.hasOwnProperty.call(options, "message");
    let message = String(hasProvidedMessage ? options.message : inputStore.message).trim();
    if (!options.attachments && attachmentsStore.pendingFiles) {
      if (!(await inputStore.waitForPendingFiles(message))) return false;
    }
    let attachmentsWithUrls = options.attachments || attachmentsStore.getAttachmentsForSending();
    let hasAttachments = attachmentsWithUrls.length > 0;

    const sendCtx = { message, attachments: attachmentsWithUrls, context: options.context || context, cancel: false };
    if (!options.skipExtensions) await callJsExtensions("send_message_before", sendCtx);
    if (sendCtx.cancel) return;
    message = sendCtx.message;
    attachmentsWithUrls = sendCtx.attachments;
    hasAttachments = attachmentsWithUrls.length > 0;
    const sendContext = options.context || context;
    const messageId = options.messageId || generateGUID();
    const shouldResetInput = !hasProvidedMessage && !options.preserveInput;

    // If empty input but has queued messages, send all queued
    if (!message && !hasAttachments && messageQueueStore.hasQueue) {
      await messageQueueStore.sendAll();
      return;
    }

    if (message || hasAttachments) {
      // A busy selected chat queues the message instead of sending it. Sends that
      // target a different chat (the setup-gate retry) must never join that queue.
      if (sendContext === context && (chatsStore.selectedContext?.running || messageQueueStore.hasQueue)) {
        messageQueueStore.addToQueue(message, attachmentsWithUrls);
        if (shouldResetInput) inputStore.reset();
        adjustTextareaHeight();
        return;
      }

      // Sending a message is an explicit intent to see the reply -- but not at the
      // cost of yanking a reader who is still scrolled up through earlier output.
      // `scrollOnNextProcessGroup` already re-arms follow-tail when the new group
      // is created, so the reply is followed from there. Only jump now when the
      // reader was at (or near) the tail.
      if (!msgs.isMessageWindowPinnedUp()) {
        msgs.scrollOnNextProcessGroup();
        forceScrollChatToBottom();
      }

      let response;

      // Clear input and attachments
      if (shouldResetInput) {
        inputStore.reset();
        adjustTextareaHeight();
      }

      // A reused attachment ID may already have an accepted row. Keep it intact
      // until the server confirms the send instead of replacing it optimistically.
      if (!options.messageId || !hasAttachments) {
        const heading = hasAttachments ? "Uploading attachments..." : "";
        // Do not await rendering; lazy plugin components can delay the POST.
        void setMessages([{ id: messageId, type: "user", heading, content: message, kvps: {} }])
          .catch((e) => toastFetchError("Error rendering message", e));
      }

      // Include attachments in the user message
      if (hasAttachments) {
        // sleep one frame to render the message before upload starts - better UX
        sleep(0);

        const formData = new FormData();
        formData.append("text", message);
        formData.append("context", sendContext);
        formData.append("message_id", messageId);

        for (let i = 0; i < attachmentsWithUrls.length; i++) {
          formData.append("attachments", attachmentsWithUrls[i].file);
        }

        response = await api.fetchApi("/message_async", {
          method: "POST",
          body: formData,
        });
      } else {
        // For text-only messages
        const data = {
          text: message,
          context: sendContext,
          message_id: messageId,
        };
        response = await api.fetchApi("/message_async", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
          },
          body: JSON.stringify(data),
        });
      }

      // Handle response
      const jsonResponse = await response.json();
      if (isLegacyAttachmentDuplicateNotice(response, jsonResponse)) {
        justToast(
          "Duplicate message ignored. This older message has no file fingerprint, so attachment contents couldn’t be compared.",
          "warning",
        );
      }
      if (response.status === 409 && jsonResponse?.code === "MESSAGE_ATTACHMENT_CONFLICT") {
        justToast("Attachments changed. Send again as a new message.", "error");
        return false;
      }
      if (!jsonResponse) {
        toast("No response returned.", "error");
      } else if (jsonResponse.model_not_configured) {
        // The backend refused the dispatch: keep the optimistic row and open the
        // setup gate. Once a model is configured the gate re-sends this message
        // with the same message id, so the row merges instead of duplicating.
        modelGateStore.start({
          message,
          attachments: attachmentsWithUrls,
          messageId,
          context: sendContext,
        });
        await setMessages(modelGateStore.syntheticMessages(sendContext));
        forceScrollChatToBottom();
        return;
      } else {
        setContext(jsonResponse.context);
      }
      return true;
    }
    return false;
  } catch (e) {
    toastFetchError("Error sending message", e); // Will use new notification system
    return false;
  } finally {
    sendMessage.inFlight = false;
    // A send that ended in the setup gate must be retried as soon as it settles;
    // dispatchPendingIfConfigured() is itself guarded against re-entry.
    void modelGateStore.dispatchPendingIfConfigured();
  }
}
globalThis.sendMessage = sendMessage;

function forceScrollChatToBottom() {
  return msgs.scrollMessageWindowToEdge("end");
}
globalThis.forceScrollChatToBottom = forceScrollChatToBottom;

export function toastFetchError(text, error) {
  console.error(text, error);
  // Use new frontend error notification system (async, but we don't need to wait)
  const errorMessage = error?.message || error?.toString() || "Unknown error";

  if (getConnectionStatus()) {
    // Backend is connected, just show the error
    toastFrontendError(`${text}: ${errorMessage}`).catch((e) =>
      console.error("Failed to show error toast:", e)
    );
  } else {
    // Backend is disconnected, show connection error
    toastFrontendError(
      `${text} (backend appears to be disconnected): ${errorMessage}`,
      "Connection Error"
    ).catch((e) => console.error("Failed to show connection error toast:", e));
  }
}
globalThis.toastFetchError = toastFetchError;

// Event listeners will be set up in DOMContentLoaded

export function updateChatInput(text) {
  if (!inputStore) {
    console.warn("`chatInput` store not found, cannot update.");
    return;
  }
  console.log("updateChatInput called with:", text);

  // Append text with proper spacing in Alpine store first.
  const currentValue = inputStore.message || "";
  const needsSpace = currentValue.length > 0 && !currentValue.endsWith(" ");
  inputStore.message = currentValue + (needsSpace ? " " : "") + text + " ";

  // Adjust height after Alpine applies store value.
  setTimeout(() => {
    adjustTextareaHeight();
  }, 0);

  console.log("Updated chat input value:", inputStore.message);
}

async function updateUserTime() {
  let userTimeElement = document.getElementById("time-date");

  while (!userTimeElement) {
    await sleep(100);
    userTimeElement = document.getElementById("time-date");
  }

  const now = new Date();
  const timezone = getUserTimezone();
  const hour12 = getUserHour12();
  const timeString = new Intl.DateTimeFormat(undefined, {
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
    hour12,
    timeZone: timezone,
  }).format(now).toLowerCase();
  const dateString = new Intl.DateTimeFormat(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    timeZone: timezone,
  }).format(now);

  // Update the HTML
  userTimeElement.innerHTML = `${timeString}<br><span id="user-date">${dateString}</span>`;
}

updateUserTime();
setInterval(updateUserTime, 1000);

async function setMessages(...params) {
  return await msgs.setMessages(...params);
}

globalThis.loadKnowledge = async function () {
  await inputStore.loadKnowledge();
};

function adjustTextareaHeight() {
  inputStore.adjustTextareaHeight();
}

export const sendJsonData = async function (url, data) {
  return await api.callJsonApi(url, data);
  // const response = await api.fetchApi(url, {
  //     method: 'POST',
  //     headers: {
  //         'Content-Type': 'application/json'
  //     },
  //     body: JSON.stringify(data)
  // });

  // if (!response.ok) {
  //     const error = await response.text();
  //     throw new Error(error);
  // }
  // const jsonResponse = await response.json();
  // return jsonResponse;
};
globalThis.sendJsonData = sendJsonData;

function generateGUID() {
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, function (c) {
    var r = (Math.random() * 16) | 0;
    var v = c === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

export function getConnectionStatus() {
  return chatTopStore.connected;
}
globalThis.getConnectionStatus = getConnectionStatus;

function setConnectionStatus(connected) {
  chatTopStore.connected = connected;
  // connectionStatus = connected;
  // // Broadcast connection status without touching Alpine directly
  // try {
  //   window.dispatchEvent(
  //     new CustomEvent("connection-status", { detail: { connected } })
  //   );
  // } catch (_e) {
  //   // no-op
  // }
}

let lastLogVersion = 0;
let lastLogStart = 0;
let lastLogGuid = "";
let lastSpokenNo = 0;
let messageSyncEpoch = 0;
let logStartInitialized = false;
let olderLogRecovery = null;
const OLDER_LOGS_CANCELLED = Symbol("older-logs-cancelled");
const olderLogCancels = new Set();

/**
 * Resolve every in-flight older-page await immediately.
 *
 * The underlying HTTP request cannot always be aborted through the shared API
 * helper, but the render queue must not stay blocked behind a page for a chat
 * the user already left: resolving the loader lets messages.js observe its own
 * generation fence and drop the stale render.
 */
function cancelOlderLogRequests() {
  for (const resolve of olderLogCancels) resolve(OLDER_LOGS_CANCELLED);
  olderLogCancels.clear();
}

/**
 * Publish the chat identity a navigation/older-page request was issued under.
 * A request that resumes after a chat switch, a guid reset, or an A->B->A
 * round trip must observe a changed identity and abort instead of merging the
 * stale response into the new transcript.
 */
function syncChatHistoryIdentity() {
  const history = document.getElementById("chat-history");
  if (!history) return;
  history.dataset.chatContext = context || "";
  history.dataset.chatSyncEpoch = String(messageSyncEpoch);
}

/**
 * Forget the log cursor without touching what is on screen.
 *
 * A forced full snapshot must not be skipped as "already applied", but dropping
 * the rendered window to achieve that blanks the chat pane until the next
 * snapshot arrives — seconds of an empty history that read as a page reload.
 * Recovery paths use this; only a real log/chat reset clears the window.
 */
export function resetLogCursor() {
  messageSyncEpoch++;
  logStartInitialized = false;
  cancelOlderLogRequests();
  syncChatHistoryIdentity();
  lastLogVersion = -1;
  lastLogStart = 0;
  lastLogGuid = "";
}

/** Drop the client's render cursor AND the painted window (chat switch, log reset).
 */
export function resetMessageSyncState() {
  messageSyncEpoch++;
  logStartInitialized = false;
  clearActiveTurnSummary();
  cancelOlderLogRequests();
  syncChatHistoryIdentity();
  try {
    msgs.resetMessageRenderState();
  } catch (_error) {}
  lastLogVersion = -1;
  lastLogStart = 0;
  lastLogGuid = "";
}

export function buildStateRequestPayload(options = {}) {
  const { forceFull = false } = options || {};
  const timezone = getUserTimezone();
  return {
    context: context || null,
    log_from: forceFull ? 0 : lastLogVersion,
    notifications_from: forceFull ? 0 : notificationStore.lastNotificationVersion || 0,
    timezone,
    collections_delta: true,
  };
}

export async function applySnapshot(snapshot, options = {}) {
  const { touchConnectionStatus = false, onLogGuidReset = null } = options || {};

  let updated = false;

  // `skipped: true` marks a snapshot that never reached the message pane. The
  // caller (sync store) must not advance its seq cursor for those: the server
  // already advanced its own cursor when it emitted the push, so claiming the
  // seq would make the lost rows look delivered forever (answer missing until a
  // reload). `updated: false` alone is not enough to signal this — a push that
  // carries no rows and the same log_version is legitimately applied.
  // Check if the snapshot is valid
  if (!snapshot || typeof snapshot !== "object") {
    console.error("Invalid snapshot payload");
    return { updated: false, skipped: true };
  }

  // deselect chat if it is requested by the backend
  if (snapshot.deselect_chat) {
    chatsStore.deselectChat();
    return { updated: false, skipped: true };
  }

  if (
    snapshot.context != context &&
    context !== null
  ) {
    return { updated: false, skipped: true };
  }
  // Accepting a snapshot for the selected context also re-seals the identity
  // fences after any reset that happened while it was in flight.
  syncChatHistoryIdentity();

  const hasCollections =
    Array.isArray(snapshot.contexts) && Array.isArray(snapshot.tasks);
  const extensionSnapshot = hasCollections
    ? snapshot
    : {
        ...snapshot,
        contexts: chatsStore.contexts,
        tasks: tasksStore.tasks,
      };
  const snapCtx = {
    snapshot: extensionSnapshot,
    willUpdateMessages: lastLogVersion != snapshot.log_version,
    skip: false,
  };
  const applyingContext = context;
  const applyingEpoch = messageSyncEpoch;
  await callJsExtensions("apply_snapshot_before", snapCtx);
  if (snapCtx.skip || context !== applyingContext || messageSyncEpoch !== applyingEpoch) return { updated: false, skipped: true };

  // If the chat has been reset, reset cursors and request a resync from the caller.
  // Note: on first snapshot after a context switch, lastLogGuid is intentionally empty,
  // so the mismatch is expected and should not trigger a second state_request/poll.
  if (lastLogGuid != snapshot.log_guid) {
    if (lastLogGuid) {
      messageSyncEpoch++;
      logStartInitialized = false;
      clearActiveTurnSummary();
      modelGateStore.resetContext(snapshot.context);
      msgs.resetMessageRenderState();
      lastLogVersion = 0;
      lastLogStart = 0;
      lastSpokenNo = 0;
      lastLogGuid = snapshot.log_guid;
      syncChatHistoryIdentity();
      if (typeof onLogGuidReset === "function") {
        await onLogGuidReset();
      }
      return { updated: false, resynced: true };
    }
    // First guid observed for this context: accept it and continue applying snapshot.
    lastLogVersion = 0;
    lastLogStart = 0;
    lastLogGuid = snapshot.log_guid;
  }

  // A delayed poll/WS response can carry a lower log version than what a newer
  // push already applied (poll fallback racing push sync). Applying it would
  // overwrite newer rows with stale copies and regress turn state, so treat it
  // as a skipped snapshot: the caller must not advance its own cursor either.
  const incomingLogVersion = Number(snapshot.log_version);
  if (Number.isFinite(incomingLogVersion) && Number.isFinite(lastLogVersion) &&
      lastLogVersion >= 0 && incomingLogVersion < lastLogVersion) {
    return { updated: false, skipped: true };
  }

  // The bounded whole-turn summary travels on every snapshot, including a
  // liveness-only state push that has no rows and the same log version. It does
  // not advance the log cursor; it only refreshes the authoritative status data.
  if (snapshot.log_turn_summary && typeof snapshot.log_turn_summary === "object") {
    setActiveTurnSummary(snapshot.log_turn_summary);
  } else if (Object.prototype.hasOwnProperty.call(snapshot, "log_turn_summary")) {
    clearActiveTurnSummary();
  }

  // A response row's completion is a SAME-`no` update push. If that push is ever
  // missed (dropped frame, skipped poll, tab returned to after the turn), the row
  // keeps `finished: false` and the answer stays raw `pre-wrap` text until a
  // reload -- the reported "markdown needs a refresh". The snapshot itself says
  // whether a turn is live, so settle stale rows here BEFORE they are rendered:
  // rendering runs before `updateProgress`, so a DOM-flag check inside the
  // renderer would still read the previous turn's flag on the final push.
  const snapshotTurnActive =
    typeof snapshot.turn_active === "boolean"
      ? snapshot.turn_active
      : Boolean(snapshot.log_progress_active);
  // Rendering consults this flag, so publish the incoming state before any
  // rows are drawn rather than using the preceding snapshot's state.
  const historyEl = document.getElementById("chat-history");
  if (historyEl) {
    if (snapshotTurnActive) historyEl.dataset.turnActive = "1";
    else delete historyEl.dataset.turnActive;
  }
  if (!snapshotTurnActive && Array.isArray(snapshot.logs)) {
    for (const row of snapshot.logs) {
      if (row?.type !== "response") continue;
      const kvps = row.kvps;
      if (!kvps || kvps.finished !== false) continue;
      row.kvps = { ...kvps, finished: true };
    }
  }

  // Merge whenever the snapshot actually carries rows, even if its version
  // matches the last one applied: a resync after a dropped/consumed push can
  // return the same version with the rows we never merged, and skipping it left
  // the chat pane showing a half-rendered answer until it was reopened.
  if (lastLogVersion != snapshot.log_version || snapshot.logs?.length) {
    updated = true;
    // Never reset the render state because a *delta* window happens to start at
    // item 0: incremental windows are `[first..last]` of the changed cursors, so
    // that wiped every rendered row and re-merged only that delta — earlier rows
    // (the user message, the answer) were never re-sent and the pane stayed
    // truncated until a reload. Real log resets arrive as a guid change (handled
    // above) or through `resetMessageSyncState()` on a forced resync.
    const _merged = modelGateStore.mergeSyntheticMessages(snapshot.logs, context);
    await setMessages(_merged);
    if (context !== applyingContext || messageSyncEpoch !== applyingEpoch) return { updated: false, skipped: true };
    afterMessagesUpdate(snapshot.logs);
  }

  lastLogVersion = snapshot.log_version;
  if (!logStartInitialized && snapshot.logs?.length) {
    lastLogStart = Number.isFinite(Number(snapshot.log_start))
      ? Number(snapshot.log_start)
      : 0;
    logStartInitialized = true;
  }
  msgs.setOlderLogAvailability(lastLogStart > 0);
  lastLogGuid = snapshot.log_guid;

  // The transcript gate keys off turn liveness, not the display flag: plugins emit
  // informational steps after the monologue ends, and every logged item re-arms
  // `log_progress_active`, so it would never clear and END would never render.
  const turnActive =
    typeof snapshot.turn_active === "boolean"
      ? snapshot.turn_active
      : snapshot.log_progress_active;
  updateProgress(snapshot.log_progress, turnActive);

  // Update notifications from snapshot
  notificationStore.updateFromPoll(snapshot);

  // set ui model vars from backend
  inputStore.applyPausedSnapshot(snapshot.paused);

  // Optional: treat snapshot application as proof of connectivity (poll path)
  if (touchConnectionStatus) {
    setConnectionStatus(true);
  }

  if (hasCollections) {
    // Update chats list using store
    chatsStore.applyContexts(snapshot.contexts);

    // Update tasks list using store
    tasksStore.applyTasks(snapshot.tasks);

    // Make sure the active context is properly selected in both lists
    // Leave an empty selection unchanged so the welcome screen stays visible.
    if (context) {
      // Update selection in both stores
      chatsStore.setSelected(context);

      const contextInChats = chatsStore.contains(context);
      const contextInTasks = tasksStore.contains(context);

      if (contextInTasks) {
        tasksStore.setSelected(context);
      }

      if (!contextInChats && !contextInTasks) {
        if (chatsStore.contexts.length > 0) {
          // If it doesn't exist in the list but other contexts do, fall back to the first
          const firstChatId = chatsStore.firstId();
          if (firstChatId) {
            setContext(firstChatId);
            chatsStore.setSelected(firstChatId);
          }
        } else if (typeof deselectChat === "function") {
          // No contexts remain – clear state so the welcome screen can surface
          deselectChat();
        }
      }
    }
  }


  // update message queue
  messageQueueStore.updateFromPoll();

  // A context switch is visually complete only after its matching snapshot
  // has rendered and the surrounding chat state has been synchronized.
  finishChatLoading(snapshot.context);

  return { updated };
}

export async function poll({ forceFull = false } = {}) {
  try {
    const timezone = getUserTimezone();

    const log_from = forceFull ? 0 : lastLogVersion;
    const requestContext = context;
    const requestEpoch = messageSyncEpoch;
    const response = await sendJsonData("/poll", {
      log_from: log_from,
      notifications_from: notificationStore.lastNotificationVersion || 0,
      context: context || null,
      timezone: timezone,
    });

    if (context !== requestContext || messageSyncEpoch !== requestEpoch) {
      return { ok: true, updated: false };
    }
    const result = await applySnapshot(response, {
      touchConnectionStatus: true,
      onLogGuidReset: poll,
    });
    return { ok: true, updated: Boolean(result && result.updated) };
  } catch (error) {
    console.error("Error:", error);
    setConnectionStatus(false);
    return { ok: false, updated: false };
  }
}
globalThis.poll = poll;

// Fetch the log page immediately before the current window and merge it so the
// message window can page older rows without reloading the whole chat.
export async function loadOlderLogs(limit = 40) {
  if (!context || lastLogStart <= 0) return false;
  const pageSize = Math.max(1, Number(limit) || 40);
  const requestContext = context;
  const requestGuid = lastLogGuid;
  const requestEpoch = messageSyncEpoch;
  const requestStart = lastLogStart;
  const from = Math.max(0, lastLogStart - pageSize);
  let cancelResolve = null;
  const cancelled = new Promise((resolve) => {
    cancelResolve = resolve;
    olderLogCancels.add(resolve);
  });
  try {
    const response = await Promise.race([
      sendJsonData("/poll", {
        context,
        log_from: 0,
        notifications_from: 0,
        timezone: getUserTimezone(),
        log_limit: lastLogStart - from,
        log_page_from: from,
      }),
      cancelled,
    ]);
    if (response === OLDER_LOGS_CANCELLED) return false;
    if (context !== requestContext || lastLogGuid !== requestGuid ||
        messageSyncEpoch !== requestEpoch || lastLogStart !== requestStart) return false;
    if (requestGuid && response?.log_guid && response.log_guid !== requestGuid) {
      if (!olderLogRecovery || olderLogRecovery.context !== requestContext || olderLogRecovery.epoch !== requestEpoch) {
        const recovery = { context: requestContext, epoch: requestEpoch };
        olderLogRecovery = recovery;
        // The loader runs inside the render queue; polling must start after it returns.
        setTimeout(async () => {
          try {
            if (context === requestContext && messageSyncEpoch === requestEpoch && lastLogGuid === requestGuid) {
              await poll({ forceFull: true });
            }
          } finally {
            if (olderLogRecovery === recovery) olderLogRecovery = null;
          }
        }, 0);
      }
      return false;
    }
    if (!Array.isArray(response?.logs) || !response.logs.length) {
      // Nothing older on the server: leave the window head alone.
      lastLogStart = 0;
      msgs.setOlderLogAvailability(false);
      return false;
    }
    const reportedStart = Number(response.log_start);
    lastLogStart = Number.isFinite(reportedStart)
      ? Math.min(lastLogStart, Math.max(0, reportedStart))
      : from;
    msgs.setOlderLogAvailability(lastLogStart > 0);
    await msgs.mergeOlderMessages(response.logs);
    return true;
  } catch (error) {
    console.error("Error loading older logs:", error);
    return false;
  } finally {
    if (cancelResolve) olderLogCancels.delete(cancelResolve);
  }
}

msgs.setOlderLogLoader(() => loadOlderLogs(40));


function afterMessagesUpdate(logs) {
  if (preferencesStore.speech) speakMessages(logs);
}

function speakMessages(logs) {
  if (skipOneSpeech) {
    skipOneSpeech = false;
    return;
  }
  // log.no, log.type, log.heading, log.content
  for (let i = logs.length - 1; i >= 0; i--) {
    const log = logs[i];

    // if already spoken, end
    // if(log.no < lastSpokenNo) break;

    // finished response
    if (log.type == "response") {
      // lastSpokenNo = log.no;
      ttsService.speakStream(
        getChatBasedId(log.no),
        log.content,
        log.kvps?.finished
      );
      return;

      // finished LLM headline, not response
    } else if (
      log.type == "agent" &&
      log.kvps &&
      log.kvps.headline &&
      log.kvps.tool_args &&
      log.kvps.tool_name != "response"
    ) {
      // lastSpokenNo = log.no;
      ttsService.speakStream(getChatBasedId(log.no), log.kvps.headline, true);
      return;
    }
  }
}

function updateProgress(progress, active) {
  if (!progress) progress = "";

  // Strip HTML tags for plain-text placeholder use
  const plainText = progress.replace(/<[^>]*>/g, "").trim();

  // Update the input store so the placeholder reflects progress
  inputStore.progressText = plainText;
  inputStore.progressActive = !!active;

  // Authoritative "the agent is still working" flag for the transcript: the
  // process-group header must not render END while a turn is live, and must
  // repaint when the turn ends (no step is drawn on that transition). It keyed
  // off "a response bubble exists", which flipped to END 1.7 s in while steps
  // kept arriving for another 13 s.
  const historyEl = document.getElementById("chat-history");
  if (historyEl) {
    if (active) {
      historyEl.dataset.turnActive = "1";
    } else {
      delete historyEl.dataset.turnActive;
      try {
        // Self-heal a dropped completion push. The response row's `finished: true`
        // arrives as a SAME-`no` update; if that push was lost, the row is still
        // flagged streaming and the answer shows raw `pre-wrap` text. The turn just
        // ended, so any such row is stale -- re-render it through the finished path.
        // This only fires on the turn-end transition, never on a live push, so a
        // running turn keeps its streaming text (no markdown flicker, no O(n)
        // reparse per delta).
        msgs.healStaleStreamingRows();
        // `data-turn-active` was just deleted, so the promoted "Reasoning" row no
        // longer belongs in the transcript. Delete exactly those rows: a full
        // `rerenderVisibleMessages()` here sets `forceMassRender`, which bypasses
        // the reuse cache and re-parses every visible answer (890 KB on a large
        // chat) on every turn end. `turnLive` stays in the render signature so any
        // later rebuild also renders correctly.
        msgs.dropLiveReasoningRows();
        // No step is drawn on the turn-end transition, so nothing would repaint the
        // header: settle it here so the group shows its END badge, real step count
        // and duration instead of the last step's badge.
        msgs.refreshProcessGroupCompletion();
      } catch (_error) {
        /* transcript not mounted yet */
      }
    }
  }

  // Tell extensions about agent status/progress changes (composer widgets).
  void callJsExtensions("agent_progress_update", {
    progress: plainText,
    active: !!active,
  });
  // Apply shimmer class to the textarea when active
  const chatInputEl = document.getElementById("chat-input");
  if (chatInputEl) {
    if (active && plainText) {
      addClassToElement(chatInputEl, "progress-active");
    } else {
      removeClassFromElement(chatInputEl, "progress-active");
    }
  }

  // Also update legacy progress bar element if it still exists
  const progressBarEl = document.getElementById("progress-bar");
  if (progressBarEl) {
    setProgressBarShine(progressBarEl, active);
    const html = msgs.convertIcons(progress);
    if (progressBarEl.innerHTML != html) {
      progressBarEl.innerHTML = html;
    }
  }
}

function setProgressBarShine(progressBarEl, active) {
  if (!progressBarEl) return;
  if (!active) {
    removeClassFromElement(progressBarEl, "shiny-text");
  } else {
    addClassToElement(progressBarEl, "shiny-text");
  }
}

globalThis.pauseAgent = async function (paused) {
  await inputStore.pauseAgent(paused);
};

function generateShortId() {
  const chars =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
  let result = "";
  for (let i = 0; i < 8; i++) {
    result += chars.charAt(Math.floor(Math.random() * chars.length));
  }
  return result;
}

export const newContext = function () {
  context = generateShortId();
  setContext(context);
};
globalThis.newContext = newContext;

export const setContext = function (id) {
  if (id == context) return;
  messageSyncEpoch++;
  logStartInitialized = false;
  clearActiveTurnSummary();
  cancelOlderLogRequests();
  inputStore.setDraftContext(id);
  context = id;
  syncChatHistoryIdentity();
  if (id) beginChatLoading(id);
  else beginChatLoading(null);
  // Always reset the log tracking variables when switching contexts
  // This ensures we get fresh data from the backend
  lastLogGuid = "";
  lastLogVersion = 0;
  lastLogStart = 0;
  lastSpokenNo = 0;

  // Stop speech when switching chats
  ttsService.stop();

  // Clear the chat history immediately to avoid showing stale content
  msgs.resetMessageRenderState();

  // Update both selected states using stores
  chatsStore.setSelected(id);
  tasksStore.setSelected(id);

  // Trigger a new WS handshake for the newly selected context (push-based sync).
  // This keeps the UI current without needing /poll during healthy operation.
  try {
    if (typeof syncStore.sendStateRequest === "function") {
      syncStore.sendStateRequest({ forceFull: true }).catch((error) => {
        console.error("[index] syncStore.sendStateRequest failed:", error);
      });
    }
  } catch (_error) {
    // no-op: sync store may not be initialized yet
  }

  //skip one speech if enabled when switching context
  if (preferencesStore.speech) skipOneSpeech = true;

  // Focus the chat input
  if (id) {
    setTimeout(() => {
      inputStore.focus();
    }, 50);
  }
};

export const deselectChat = function () {
  // Clear current context to show welcome screen
  setContext(null);

  // Clear selections so we don't auto-restore
  sessionStorage.removeItem("lastSelectedChat");
  sessionStorage.removeItem("lastSelectedTask");

  // Clear the chat history
  msgs.resetMessageRenderState();
};
globalThis.deselectChat = deselectChat;

export const getContext = function () {
  return context;
};
globalThis.getContext = getContext;
globalThis.setContext = setContext;

export const getChatBasedId = function (id) {
  return context + "-" + globalThis.resetCounter + "-" + id;
};

function addClassToElement(element, className) {
  element.classList.add(className);
}

function removeClassFromElement(element, className) {
  element.classList.remove(className);
}

export function justToast(text, type = "info", timeout = 5000, group = "", copyable = true) {
  notificationStore.addFrontendToastOnly(type, text, "", timeout / 1000, group, undefined, copyable);
}
globalThis.justToast = justToast;

export function toast(text, type = "info", timeout = 5000) {
  // Convert timeout from milliseconds to seconds for new notification system
  const display_time = Math.max(timeout / 1000, 1); // Minimum 1 second

  // Use new frontend notification system based on type
  switch (type.toLowerCase()) {
    case "error":
      return notificationStore.frontendError(text, "Error", display_time);
    case "success":
      return notificationStore.frontendInfo(text, "Success", display_time);
    case "warning":
      return notificationStore.frontendWarning(text, "Warning", display_time);
    case "info":
    default:
      return notificationStore.frontendInfo(text, "Info", display_time);
  }
}
globalThis.toast = toast;


import { store as _chatNavigationStore } from "/components/chat/navigation/chat-navigation-store.js";


// Navigation logic in chat-navigation-store.js
// forceScrollChatToBottom is kept here as it is used by system events


// setInterval(poll, 250);

async function startPolling() {
  // Fallback polling cadence:
  // - DISCONNECTED: do not poll (transport down, avoid request spam)
  // - HANDSHAKE_PENDING/DEGRADED: steady fallback cadence to keep UI responsive
  const degradedIntervalMs = 250;
  let missingSyncSinceMs = null;
  let consecutivePollFailures = 0;
  let lastHandshakeKickMs = 0;
  const startedAtMs = Date.now();
  const initialNoPollGraceMs = 2000;
  let pollInFlight = false;

  async function _doPoll() {
    const tickStartedAt = Date.now();
    let nextInterval = degradedIntervalMs;

    try {
      const syncMode = typeof syncStore.mode === "string" ? syncStore.mode : null;
      // Polling is a fallback. In V1:
      // - DEGRADED: poll at fallback cadence to keep the UI usable while WS sync is unavailable.
      // - DISCONNECTED: do not poll; rely on Socket.IO reconnect and avoid console/network spam.
      // Safety net: if the sync store never loads, start polling after a short grace period.
      if (!syncStore || !syncMode) {
        if (missingSyncSinceMs == null) {
          missingSyncSinceMs = Date.now();
        }
      } else {
        missingSyncSinceMs = null;
      }

      const shouldPoll =
        syncMode === "DEGRADED" ||
        (missingSyncSinceMs != null && Date.now() - missingSyncSinceMs > 2000);
      if (!shouldPoll) {
        setTimeout(_doPoll.bind(this), nextInterval);
        return;
      }

      if (pollInFlight) {
        setTimeout(_doPoll.bind(this), nextInterval);
        return;
      }

      // Avoid a “single poll on boot” while the websocket handshake is racing to take over.
      if (Date.now() - startedAtMs < initialNoPollGraceMs && (!syncStore || !syncMode)) {
        setTimeout(_doPoll.bind(this), nextInterval);
        return;
      }

      // Call through `globalThis.poll` so test harnesses (and future instrumentation)
      // can wrap/spy on polling behaviour. Fall back to the module-local function
      // if the global is unavailable.
      const pollFn = typeof globalThis.poll === "function" ? globalThis.poll : poll;
      pollInFlight = true;
      let result;
      try {
        result = await pollFn();
      } finally {
        pollInFlight = false;
      }
      const pollOk = Boolean(result && result.ok);

      if (!pollOk) {
        consecutivePollFailures += 1;
      } else {
        consecutivePollFailures = 0;
      }

      // If we are degraded but polling repeatedly fails, upgrade to DISCONNECTED.
      if (
        syncStore &&
        syncMode === "DEGRADED" &&
        !pollOk &&
        consecutivePollFailures >= 3
      ) {
        syncStore.mode = "DISCONNECTED";
      }

      // If we're polling and the backend responds, try to re-establish push sync immediately.
      if (syncStore && pollOk) {
        const now = Date.now();
        const modeNow = typeof syncStore.mode === "string" ? syncStore.mode : null;
        const kickCooldownMs = modeNow === "DISCONNECTED" ? 0 : 3000;
        const eligible =
          (modeNow === "DISCONNECTED" || modeNow === "DEGRADED") &&
          typeof syncStore.sendStateRequest === "function" &&
          now - lastHandshakeKickMs >= kickCooldownMs;
        if (eligible) {
          lastHandshakeKickMs = now;
          syncStore.sendStateRequest({ forceFull: true }).catch(() => {});
        }
      }

      const effectiveMode =
        syncStore && typeof syncStore.mode === "string" ? syncStore.mode : syncMode;
      nextInterval =
        effectiveMode === "DEGRADED" || effectiveMode === "HANDSHAKE_PENDING"
          ? degradedIntervalMs
          : degradedIntervalMs;
    } catch (error) {
      console.error("Error:", error);
    }

    // Call the function again after the selected interval
    const elapsedMs = Date.now() - tickStartedAt;
    const delayMs = Math.max(0, nextInterval - elapsedMs);
    setTimeout(_doPoll.bind(this), delayMs);
  }

  _doPoll();
}

// All initializations and event listeners are now consolidated here
document.addEventListener("DOMContentLoaded", function () {
  // Assign DOM elements to variables now that the DOM is ready
  leftPanel = document.getElementById("left-panel");
  rightPanel = document.getElementById("right-panel");
  container = document.querySelector(".container");
  chatInput = document.getElementById("chat-input");
  sendButton = document.getElementById("send-button");
  inputSection = document.getElementById("input-section");
  statusSection = document.getElementById("status-section");
  progressBar = document.getElementById("progress-bar");
  autoScrollSwitch = document.getElementById("auto-scroll-switch");
  timeDate = document.getElementById("time-date-container");
  syncChatLoadingSplash();


  // Start polling for updates
  startPolling();
});

/*
 * A0 Chat UI
 *
 * Unified sidebar layout:
 * - Both Chats and Tasks lists are always visible in a vertical layout
 * - Both lists are sorted by creation time (newest first)
 * - Tasks use the same context system as chats for communication with the backend
 */

import { createStore } from "/js/AlpineStore.js";
import { getNamespacedClient } from "/js/websocket.js";
import { invalidateCsrfToken } from "/js/api.js";
import { getMessageCacheKey } from "/js/message-window.js";
import { applySnapshot, buildStateRequestPayload, resetLogCursor } from "/index.js";
import { store as chatTopStore } from "/components/chat/top-section/chat-top-store.js";
import { store as notificationStore } from "/components/notifications/notification-store.js";
import * as Extensions from "/js/extensions.js"

const stateSocket = getNamespacedClient("/ws");
stateSocket.addHandlers(["ws_webui"]);

const SYNC_MODES = {
  DISCONNECTED: "DISCONNECTED",
  HANDSHAKE_PENDING: "HANDSHAKE_PENDING",
  HEALTHY: "HEALTHY",
  DEGRADED: "DEGRADED",
};

function isDevelopmentRuntime() {
  return Boolean(globalThis.runtimeInfo?.isDevelopment);
}

function isSyncDebugEnabled() {
  try {
    let value = globalThis.localStorage?.getItem("a0_debug_sync");
    if (isDevelopmentRuntime()) {
      globalThis.localStorage?.setItem("a0_debug_sync", "true");
      value = "true";
    }
    return value === "true";
  } catch (_error) {
    return false;
  }
}

function debug(...args) {
  if (!isSyncDebugEnabled()) return;
  // eslint-disable-next-line no-console
  console.debug(...args);
}


function isRestartToastActive() {
  return (
    Array.isArray(notificationStore.toastStack) &&
    notificationStore.toastStack.some((toast) => toast && toast.group === "restart")
  );
}

const model = {
  mode: SYNC_MODES.DISCONNECTED,
  initialized: false,
  needsHandshake: false,
  handshakePromise: null,
  _pushQueue: Promise.resolve(),
  _pendingPush: null,
  _handshakeQueued: false,
  _queuedPayload: null,
  _inFlightPayload: null,
  _seenFirstConnect: false,
  _lastConnectWasFirst: true,
  _pendingReconnectToast: null,
  _wasDegraded: false,
  _degradedToastShown: false,
  _degradedToastTimer: null,
  _degradedToastDelayMs: 100,
  _handshakeRetryTimer: null,
  _handshakeRetryAttempt: 0,
  _handshakeRetryBaseMs: 500,
  _handshakeRetryCapMs: 5000,
  _handshakeFailureCount: 0,
  _forceReconnectCooldownMs: 5000,
  _lastForceReconnectAtMs: 0,
  _forceReconnectThreshold: 3,
  _suppressDisconnectToastOnce: false,

  runtimeEpoch: null,
  seqBase: 0,
  lastSeq: 0,

  // --- stall watchdog -------------------------------------------------------
  // The server can keep streaming while the chat pane stops reflecting it (a
  // dropped merge/redraw leaves the last answer spinning until the chat is
  // reopened). Watch the rendered log while a turn is active and, if it stops
  // changing although pushes keep arriving, drop the render state and ask for a
  // full snapshot.
  _watchdogTimer: null,
  _lastPushAt: 0,
  _lastProgressActive: false,
  _lastResyncAt: 0,
  _lastRenderedLen: -1,
  _lastRenderedChangeAt: 0,
  _lastResponseText: "",
  _lastResponseKey: "",
  _settleTimer: null,
  _settledKey: "",
  _quietHealedKey: "",
  _lastContext: null,
  _healedKey: "",
  WATCHDOG_INTERVAL_MS: 2000,
  STALL_MS: 4000,
  PUSH_RECENT_MS: 3000,
  STALL_RESYNC_COOLDOWN_MS: 10000,
  QUIET_STALL_MS: 5000,

  _startWatchdog() {
    if (this._watchdogTimer || typeof setInterval !== "function") return;
    // Browser-only: headless harnesses (Node) have no DOM to watch, and a live
    // interval would keep their event loop busy forever.
    if (typeof document === "undefined") return;
    this._watchdogTimer = setInterval(() => this._checkStall(), this.WATCHDOG_INTERVAL_MS);
    this._watchdogTimer?.unref?.();
  },

  _heal(reason) {
    const now = Date.now();
    // Callers must know whether the resync actually ran: marking work "healed"
    // while the cooldown suppressed it leaves that row unverified forever.
    if (now - this._lastResyncAt < this.STALL_RESYNC_COOLDOWN_MS) return false;
    this._lastResyncAt = now;
    this._lastRenderedChangeAt = now;
    console.warn(`[syncStore] ${reason}; forcing full resync`);
    // Non-destructive: keep the painted rows while the authoritative snapshot
    // arrives, so recovery never blanks the pane.
    resetLogCursor();
    this.sendStateRequest({ forceFull: true }).catch((error) => {
      console.error("[syncStore] resync failed:", error);
    });
    return true;
  },

  /** Verify once per answer row that it actually reached the DOM.

   * Structural on purpose: the rendered container carries
   * `data-message-key="<id>:<type>"`, while a text probe can be satisfied by the
   * user's own message echoing the same words.
   *
   * Deferred on purpose: `applySnapshot` resolves after the stores were mutated,
   * not after Alpine flushed the effects, so a synchronous probe ran against the
   * pre-push DOM and "healed" a row that was about to paint — a full resync
   * (render-state reset + forced snapshot) fired at the end of healthy turns.
   */
  _nextPaint() {
    return new Promise((resolve) => {
      if (typeof requestAnimationFrame !== "function") {
        setTimeout(resolve, 16);
        return;
      }
      requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
    });
  },

  _answerRowText(key) {
    try {
      const row = document.querySelector(`[data-message-key="${CSS.escape(key)}"]`);
      if (!row) return null;
      const body = row.querySelector(".msg-content[data-streaming='1']") ||
        row.querySelector(".msg-content") || row;
      return body.textContent || "";
    } catch (_error) {
      return ""; // Cannot prove absence: treat as present.
    }
  },

  async _verifyAnswerRendered() {
    const key = this._lastResponseKey;
    if (!key || this._healedKey === key) return;
    const expected = String(this._lastResponseText || "").trim();
    for (let attempt = 0; attempt < 4; attempt += 1) {
      await this._nextPaint();
      if (this._lastResponseKey !== key) return; // superseded by a newer answer
      const rendered = this._answerRowText(key);
      if (rendered === null) continue; // not painted yet
      // A row that exists but stops short of the pushed content means a push was
      // consumed without reaching the pane (dropped delta, skipped snapshot,
      // renderer behind). Resync instead of leaving a truncated answer that only
      // a manual reload fixes.
      const painted = rendered.trim();
      const complete = !expected ||
        painted.length >= expected.length * 0.98 ||
        painted.endsWith(expected.slice(-40));
      if (complete) {
        this._healedKey = key;
        return;
      }
    }
    if (this._heal("answer row missing or truncated in the DOM")) {
      this._healedKey = key;
    }
  },

  /**
   * Confirm the finished answer against the server's own copy.
   *
   * A turn's last content write can be consumed by the client without reaching
   * the pane (delta applied while the renderer was behind, snapshot skipped,
   * profile hook throwing). Nothing in the pushed stream can prove that, so at
   * turn end ask the server for the newest response row and repair once when the
   * rendered row is shorter. One cheap request per turn; the repair is a forced
   * full snapshot, which re-merges the row from the authoritative log.
   */
  _scheduleSettleFinalAnswer() {
    if (this._settleTimer) return;
    const key = this._lastResponseKey;
    if (key && this._settledKey === key) return; // already verified this answer
    this._settleTimer = setTimeout(() => {
      this._settleTimer = null;
      void this._settleFinalAnswer();
    }, 1200);
  },

  /** Newest non-empty answer row currently painted, as `{key, text}`. */
  _paintedAnswer() {
    try {
      const rows = [...document.querySelectorAll('[data-message-key*=":response"]')];
      for (let index = rows.length - 1; index >= 0; index -= 1) {
        const row = rows[index];
        const body = row.querySelector(".msg-content[data-streaming='1']") ||
          row.querySelector(".msg-content") || row;
        const text = String(body.textContent || "").trim();
        if (text) return { key: row.dataset.messageKey || "", text };
      }
    } catch (_error) {}
    return null;
  },

  /**
   * Confirm the finished answer against the server's own copy.
   *
   * A turn's last content write can reach the client and still not reach the pane
   * (delta consumed while the renderer was behind, snapshot skipped, profile hook
   * throwing). Nothing in the pushed stream can prove that, so at turn end ask
   * the server for the newest response row and repair once when the painted row
   * is shorter. One cheap request per turn; the repair is a forced full snapshot,
   * which re-merges the row from the authoritative log — the reload the user
   * should not have to do.
   */
  async _settleFinalAnswer() {
    const send = globalThis.sendJsonData;
    if (typeof send !== "function") return;
    if (typeof document === "undefined" || document.visibilityState !== "visible") return;
    const painted = this._paintedAnswer();
    if (!painted) return;
    let server = "";
    try {
      // Reuse the app's own request values: a literal here would differ from the
      // browser timezone every real snapshot sends, and the server fires the
      // `_office` timezone_changed hook whenever a request's timezone differs
      // from the previous one.
      const base = buildStateRequestPayload();
      const tail = await send("/poll", {
        ...base,
        context: this._lastContext || base.context,
        log_from: 0,
        log_limit: 6,
      });
      for (const row of tail?.logs || []) {
        if (row?.type !== "response") continue;
        const body = String(row.content || "").trim();
        if (body) server = body;
      }
    } catch (_error) {
      return; // Cannot verify: leave the painted row alone.
    }
    if (!server) return;
    // Markdown rendering legitimately shortens the text (syntax markers, list
    // bullets), so length is not proof. The answer's own ending is: when the
    // painted row does not end where the server's copy ends, content is missing.
    const norm = (value) => String(value || "").replace(/\s+/g, " ").trim();
    const paintedNorm = norm(painted.text);
    const serverNorm = norm(server);
    const ending = serverNorm.slice(-48);
    if (paintedNorm.endsWith(ending) || paintedNorm.endsWith(ending.slice(-24))) return;
    // A row that is merely formatted differently (markdown markers, trailing
    // whitespace) is not truncated. Require real missing content: the painted row
    // must be materially shorter than the server copy as well as mistailed.
    if (paintedNorm.length > serverNorm.length - 40) return;
    if (this._settledKey === painted.key) return; // already repaired this row
    this._settledKey = painted.key;
    debug("[syncStore] answer truncated in pane, repairing", {
      painted: painted.text.length,
      server: server.length,
    });
    resetLogCursor();
    try {
      await this.sendStateRequest({ forceFull: true });
    } catch (_error) {
      // Fall back to the polling path (the only channel while DEGRADED).
      if (typeof globalThis.poll === "function") {
        try {
          await globalThis.poll();
        } catch (_err) {}
      }
    }
  },

  /** Key of the newest answer row while it is still marked as streaming. */
  _streamingAnswerKey() {
    try {
      const rows = [...document.querySelectorAll('[data-message-key*=":response"]')];
      for (let index = rows.length - 1; index >= 0; index -= 1) {
        const row = rows[index];
        if (row.querySelector(".msg-content[data-streaming='1']")) {
          return row.dataset.messageKey || "";
        }
      }
    } catch (_error) {}
    return "";
  },

  _checkStall() {
    try {
      if (!this.initialized || this.mode !== SYNC_MODES.HEALTHY) return;
      if (typeof document === "undefined" || document.visibilityState !== "visible") return;
      const now = Date.now();
      const history = document.getElementById("chat-history");
      const text = history ? history.textContent || "" : "";

      // 1. Quiet stall: the row still shows the live-stream node but pushes have
      //    stopped. That is the "turn ended, answer stuck mid-stream until reload"
      //    shape, and no later push will repair it, so ask the server once.
      const streamingKey = this._streamingAnswerKey();
      if (streamingKey && now - this._lastPushAt > this.QUIET_STALL_MS) {
        if (this._quietHealedKey !== streamingKey) {
          if (this._heal("answer still streaming after the stream went quiet")) {
            this._quietHealedKey = streamingKey;
          }
        }
        return;
      }

      // 2. Streaming stall: the server keeps pushing but nothing renders.
      if (now - this._lastPushAt > this.PUSH_RECENT_MS) return;
      const length = text.length;
      if (length !== this._lastRenderedLen) {
        this._lastRenderedLen = length;
        this._lastRenderedChangeAt = now;
        return;
      }
      if (!this._lastRenderedChangeAt) this._lastRenderedChangeAt = now;
      if (now - this._lastRenderedChangeAt < this.STALL_MS) return;
      this._heal("log render stalled");
    } catch (_error) {}
  },

  _setMode(newMode, reason = "") {
    const oldMode = this.mode;
    if (oldMode === newMode) return;
    this.mode = newMode;
    debug("[syncStore] Mode transition:", oldMode, "→", newMode, reason ? `(${reason})` : "");

    if (newMode !== SYNC_MODES.DEGRADED) {
      if (this._degradedToastTimer) {
        clearTimeout(this._degradedToastTimer);
        this._degradedToastTimer = null;
      }
    }

    if (newMode === SYNC_MODES.DISCONNECTED) {
      this._wasDegraded = false;
      this._degradedToastShown = false;
    }

    if (newMode === SYNC_MODES.DEGRADED) {
      this._wasDegraded = true;
      if (this._degradedToastShown || this._degradedToastTimer) {
        return;
      }
      this._degradedToastTimer = setTimeout(() => {
        this._degradedToastTimer = null;
        this._degradedToastShown = true;
        notificationStore
          .frontendNotification({
            type: "warning",
            message: "WebSocket connection problems - using polling fallback",
            title: "Connection",
            group: "sync-mode",
            frontendOnly: true,
            copyable: false,
          })
          .catch((error) => {
            console.error("[syncStore] degraded toast failed:", error);
          });
      }, this._degradedToastDelayMs);
      return;
    }

    if (newMode === SYNC_MODES.HEALTHY) {
      if (this._degradedToastShown) {
        notificationStore
          .frontendSuccess(
            "WebSocket connection restored",
            "Connection",
            4,
            "sync-mode",
            undefined,
            true
          )
          .catch((error) => {
            console.error("[syncStore] recovery toast failed:", error);
          });
      }
      this._wasDegraded = false;
      this._degradedToastShown = false;
    }
  },

  _clearHandshakeRetry() {
    if (this._handshakeRetryTimer) {
      clearTimeout(this._handshakeRetryTimer);
      this._handshakeRetryTimer = null;
    }
  },

  _scheduleHandshakeRetry(reason, forceReconnect = false) {
    if (this._handshakeRetryTimer) return;
    if (!this.needsHandshake) return;
    if (!stateSocket.isConnected()) return;

    const attempt = Math.max(0, Number(this._handshakeRetryAttempt) || 0);
    const delayMs = Math.min(this._handshakeRetryCapMs, this._handshakeRetryBaseMs * 2 ** attempt);
    this._handshakeRetryAttempt = attempt + 1;

    debug("[syncStore] scheduling handshake retry", {
      reason,
      attempt,
      delayMs,
      forceReconnect,
    });
    this._handshakeRetryTimer = setTimeout(() => {
      this._handshakeRetryTimer = null;
      if (!stateSocket.isConnected()) return;
      if (!this.needsHandshake) return;
      if (forceReconnect) {
        this._forceReconnect(reason);
        return;
      }
      this.sendStateRequest({ forceFull: true }).catch((error) => {
        console.error("[syncStore] handshake retry failed:", error);
      });
    }, delayMs);
  },

  _handleHandshakeFailure(reason) {
    this._handshakeFailureCount += 1;
    debug("[syncStore] handshake failure tracked", {
      reason,
      count: this._handshakeFailureCount,
      threshold: this._forceReconnectThreshold,
    });
    if (this._handshakeFailureCount < this._forceReconnectThreshold) {
      this._scheduleHandshakeRetry(reason, false);
      return;
    }
    this._handshakeFailureCount = 0;
    this._scheduleHandshakeRetry(reason, true);
  },

  _forceReconnect(reason) {
    const now = Date.now();
    if (now - this._lastForceReconnectAtMs < this._forceReconnectCooldownMs) {
      return;
    }
    this._lastForceReconnectAtMs = now;
    this._suppressDisconnectToastOnce = true;
    debug("[syncStore] forcing socket reconnect", { reason });
    try {
      invalidateCsrfToken();
    } catch (_error) {
      // no-op
    }
    try {
      stateSocket.disconnect();
    } catch (error) {
      console.error("[syncStore] forced disconnect failed:", error);
    }
    this.needsHandshake = true;
    this._clearHandshakeRetry();
    this._handshakeRetryAttempt = 0;
    stateSocket.connect().catch((error) => {
      console.error("[syncStore] forced reconnect failed:", error);
    });
  },

  async _flushPendingReconnectToast() {
    const pending = this._pendingReconnectToast;
    if (!pending) return;
    this._pendingReconnectToast = null;

    try {
      if (pending === "restart") {
        await notificationStore.frontendSuccess(
          "Restarted",
          "System Restart",
          5,
          "restart",
          undefined,
          true,
        );
        return;
      }
      await notificationStore.frontendSuccess(
        "Reconnected",
        "Connection",
        3,
        "reconnect",
        undefined,
        true,
      );
    } catch (error) {
      console.error("[syncStore] reconnect toast failed:", error);
    }
  },

  async init() {
    if (this.initialized) return;
    this.initialized = true;

    try {
      stateSocket.onConnect((info) => {
        chatTopStore.connected = true;
        debug("[syncStore] websocket connected", { needsHandshake: this.needsHandshake });

        const firstConnect = Boolean(info && info.firstConnect);
        this._lastConnectWasFirst = firstConnect;
        if (firstConnect) {
          this._seenFirstConnect = true;
        } else if (this._seenFirstConnect) {
          const runtimeChanged = Boolean(info && info.runtimeChanged);
          this._pendingReconnectToast = runtimeChanged ? "restart" : "reconnect";
        }
        this._clearHandshakeRetry();
        this._handshakeRetryAttempt = 0;

        // Always re-handshake on every Socket.IO connect.
        //
        // The backend StateMonitor tracking is per-sid and starts with seq_base=0 on a
        // newly connected sid. If a tab misses the 'disconnect' event (e.g. browser
        // suspended overnight) it can look HEALTHY locally while never sending a
        // fresh state_request, so pushes are gated and logs appear to stall.
        this.sendStateRequest({ forceFull: true }).catch((error) => {
          console.error("[syncStore] connect handshake failed:", error);
        });
      });

      stateSocket.onDisconnect(() => {
        chatTopStore.connected = false;
        const restartToastActive = isRestartToastActive();
        this._setMode(
          SYNC_MODES.DISCONNECTED,
          restartToastActive ? "ws disconnect (restart toast active)" : "ws disconnect",
        );
        this.needsHandshake = true;
        this._clearHandshakeRetry();
        debug("[syncStore] websocket disconnected");

        // Tab-local UX: brief "Disconnected" toast. This intentionally does not go through
        // the backend notification pipeline (no cross-tab intent, avoids request storms).
        // Uses the same group as "Reconnected" so the reconnect toast replaces it if still visible.
        const suppressToast = this._suppressDisconnectToastOnce;
        this._suppressDisconnectToastOnce = false;
        if (this._seenFirstConnect && !restartToastActive && !suppressToast) {
          notificationStore
            .frontendNotification({
              type: "warning",
              message: "Disconnected",
              title: "Connection",
              group: "reconnect",
              frontendOnly: true,
              copyable: false,
            })
            .catch((error) => {
              console.error("[syncStore] disconnected toast failed:", error);
            });
        }
      });

      await stateSocket.on("state_push", (envelope) => {
        this._enqueuePush(envelope);
      });
      debug("[syncStore] subscribed to state_push");

      await stateSocket.on("server_restart", (envelope) => {
        // Avoid showing restart toast on the initial connect; prefer reconnect flows.
        if (this._lastConnectWasFirst) return;
        const runtimeId = envelope?.data?.runtimeId || null;
        debug("[syncStore] server_restart received", { runtimeId });
        this._pendingReconnectToast = "restart";
      });
      debug("[syncStore] subscribed to server_restart");

      // handle all requests with extensions
      await stateSocket.on("*", (eventType, envelope) => {
        // console.log(`[syncStore] *${eventType} received`);
        this.handleEvent(eventType, envelope)
      });

      await this.sendStateRequest({ forceFull: true });
    } catch (error) {
      console.error("[syncStore] init failed:", error);
      // Initialization failures often mean the socket can't connect; treat as disconnected.
      this._setMode(SYNC_MODES.DISCONNECTED, "init failed");
    }
  },

  async handleEvent(eventType, envelope){
    await Extensions.callJsExtensions("webui_ws_push", eventType, envelope);
  },

  async sendStateRequest(options = {}) {
    const { forceFull = false } = options || {};
    const payload = buildStateRequestPayload({ forceFull });
    return await this._sendStateRequestPayload(payload);
  },

  async _sendStateRequestPayload(payload) {
    if (this.handshakePromise) {
      const inFlight = this._inFlightPayload;
      if (
        inFlight &&
        payload &&
        payload.context === inFlight.context &&
        typeof payload.log_from === "number" &&
        typeof payload.notifications_from === "number" &&
        typeof inFlight.log_from === "number" &&
        typeof inFlight.notifications_from === "number"
      ) {
        const stronger =
          payload.log_from <= inFlight.log_from &&
          payload.notifications_from <= inFlight.notifications_from &&
          (payload.log_from < inFlight.log_from ||
            payload.notifications_from < inFlight.notifications_from);
        if (!stronger) {
          debug("[syncStore] state_request ignored (in-flight stronger/equal)", payload);
          return await this.handshakePromise;
        }
      }

      // Coalesce repeated requests while a handshake is in-flight. This is important
      // for fast context switching and resync flows where multiple requests can happen
      // back-to-back with different contexts/offsets.
      this._handshakeQueued = true;
      const queued = this._queuedPayload;
      if (!queued || !payload || payload.context !== queued.context) {
        this._queuedPayload = payload;
      } else if (
        typeof payload.log_from === "number" &&
        typeof payload.notifications_from === "number" &&
        typeof queued.log_from === "number" &&
        typeof queued.notifications_from === "number"
      ) {
        // Keep the "strongest" request: smaller offsets (0) mean a more complete resync.
        const queuedStrongerOrEqual =
          queued.log_from <= payload.log_from && queued.notifications_from <= payload.notifications_from;
        if (!queuedStrongerOrEqual) {
          this._queuedPayload = payload;
        }
      }
      debug("[syncStore] state_request coalesced (handshake in-flight)", payload);
      return await this.handshakePromise;
    }

    this._inFlightPayload = payload;
    this.handshakePromise = (async () => {
      this._setMode(SYNC_MODES.HANDSHAKE_PENDING, "sendStateRequest");

      let response;
      try {
        debug("[syncStore] state_request sent", payload);
        response = await stateSocket.request("state_request", payload, { timeoutMs: 2000 });
      } catch (error) {
        this.needsHandshake = true;
        // If the socket isn't connected, we are disconnected (poll may or may not work).
        // If the socket is connected but the request failed/timed out, treat as degraded (poll fallback).
        this._setMode(
          stateSocket.isConnected() ? SYNC_MODES.DEGRADED : SYNC_MODES.DISCONNECTED,
          "state_request failed",
        );
        this._handleHandshakeFailure("state_request failed");
        throw error;
      }

      const first = response && Array.isArray(response.results) ? response.results[0] : null;
      if (!first || first.ok !== true || !first.data) {
        const code =
          first && first.error && typeof first.error.code === "string"
            ? first.error.code
            : "HANDSHAKE_FAILED";
        this._setMode(SYNC_MODES.DEGRADED, `handshake failed: ${code}`);
        this.needsHandshake = true;
        this._handleHandshakeFailure(`handshake failed: ${code}`);
        throw new Error(`state_request failed: ${code}`);
      }

      const data = first.data;
      if (typeof data.runtime_epoch === "string") {
        this.runtimeEpoch = data.runtime_epoch;
      }
      if (typeof data.seq_base === "number" && Number.isFinite(data.seq_base)) {
        this.seqBase = data.seq_base;
        this.lastSeq = data.seq_base;
      }

      this.needsHandshake = false;
      this._handshakeFailureCount = 0;
      this._clearHandshakeRetry();
      this._handshakeRetryAttempt = 0;
      this._setMode(SYNC_MODES.HEALTHY, "handshake ok");
    })().finally(() => {
      this.handshakePromise = null;
      this._inFlightPayload = null;

      if (this._handshakeQueued) {
        const queuedPayload = this._queuedPayload;
        this._handshakeQueued = false;
        this._queuedPayload = null;
        if (queuedPayload) {
          debug("[syncStore] sending queued state_request", queuedPayload);
          Promise.resolve().then(() => {
            this._sendStateRequestPayload(queuedPayload).catch((error) => {
              console.error("[syncStore] queued state_request failed:", error);
            });
          });
        }
      }
    });

    return await this.handshakePromise;
  },

  /**
   * Fold a newly arrived push into the one still waiting for the renderer.
   *
   * The server advances *its* cursor when it emits a push, so a queued push that
   * is thrown away takes its rows with it: if a row's last content change only
   * travelled in that push, the pane keeps the stale row until a reload — the
   * frozen mid-stream answer. Rows are keyed by message cache key, so the union
   * keeps every touched row with the newest content, `firstSeq` keeps the
   * earliest unrendered sequence (so the gap check stays meaningful), and the
   * newest snapshot supplies context/guid/version/collections.
   */
  _mergePendingPush(pending, envelope) {
    const previous = pending?.data?.snapshot;
    const data = envelope?.data;
    const snapshot = data?.snapshot;
    if (!previous || !snapshot) return false;
    // Different runtime, chat or log: merging would mix separate logs.
    if (data.runtime_epoch !== pending.data.runtime_epoch) return false;
    if (snapshot.context !== previous.context) return false;
    if (snapshot.log_guid !== previous.log_guid) return false;
    // A late/replayed push carries older content; folding it would move rows
    // backwards. Only strictly newer sequences may merge.
    if (!(Number(data.seq) > Number(pending.data.seq))) return false;

    const logs = snapshot.logs?.[0]?.no === 0
      ? snapshot.logs
      : [...new Map([...(previous.logs || []), ...(snapshot.logs || [])]
          .map((log) => [getMessageCacheKey(log), log])).values()];
    const notifications = snapshot.notifications_guid !== previous.notifications_guid
      ? snapshot.notifications
      : [...(previous.notifications || []), ...(snapshot.notifications || [])];
    pending.data = {
      ...data,
      snapshot: {
        ...snapshot,
        logs,
        notifications,
        contexts: snapshot.contexts ?? previous.contexts,
        tasks: snapshot.tasks ?? previous.tasks,
      },
    };
    return true;
  },

  _enqueuePush(envelope) {
    const data = envelope?.data;
    // Any waiting batch must be folded, never discarded: the server advanced its
    // cursor when it emitted that push, so rows that only travelled in it would
    // be lost for good (the frozen mid-stream answer that needed a reload).
    if (this._mergePendingPush(this._pendingPush, envelope)) return;

    // Keep one pending batch behind the in-flight render.
    this._pendingPush = { ...envelope, firstSeq: data?.seq };
    const push = this._pendingPush;
    this._pushQueue = this._pushQueue
      .then(() => {
        if (this._pendingPush === push) this._pendingPush = null;
        return this._handlePush(push);
      })
      .catch((error) => {
        console.error("[syncStore] state_push handler failed:", error);
      });
  },

  async _handlePush(envelope) {
    this._startWatchdog();
    this._lastPushAt = Date.now();
    if (this.mode === SYNC_MODES.DEGRADED) {
      debug("[syncStore] ignoring state_push while DEGRADED");
      return;
    }

    const data = envelope && envelope.data ? envelope.data : null;
    if (!data || typeof data !== "object") return;

    if (typeof data.runtime_epoch === "string") {
      if (this.runtimeEpoch && this.runtimeEpoch !== data.runtime_epoch) {
        debug("[syncStore] runtime_epoch mismatch -> resync", {
          current: this.runtimeEpoch,
          incoming: data.runtime_epoch,
        });
        this._setMode(SYNC_MODES.HANDSHAKE_PENDING, "runtime_epoch mismatch");
        resetLogCursor();
        await this.sendStateRequest({ forceFull: true });
        return;
      }
      this.runtimeEpoch = data.runtime_epoch;
    }

    const incomingSeq = typeof data.seq === "number" && Number.isFinite(data.seq)
      ? data.seq
      : null;
    if (incomingSeq !== null) {
      const expected = this.lastSeq + 1;
      if (this.lastSeq > 0 && (envelope.firstSeq ?? incomingSeq) !== expected) {
        debug("[syncStore] seq gap/out-of-order -> resync", {
          lastSeq: this.lastSeq,
          expected,
          incoming: incomingSeq,
        });
        this._setMode(SYNC_MODES.HANDSHAKE_PENDING, "seq gap");
        // The forced full snapshot carries the version we already claim; without
        // dropping the cursor `applySnapshot` skips setMessages and the pane keeps
        // the pre-gap rows. Only the cursor is dropped — clearing the painted
        // window here blanked the chat mid-turn.
        resetLogCursor();
        await this.sendStateRequest({ forceFull: true });
        return;
      }
    }

    if (data.snapshot && typeof data.snapshot === "object") {
      const applied = await applySnapshot(data.snapshot, {
        onLogGuidReset: async () => {
          debug("[syncStore] log_guid reset -> resync (forceFull)");
          resetLogCursor();
          await this.sendStateRequest({ forceFull: true });
        },
      });
      // A snapshot that never reached the pane (deselect, a chat switch racing the
      // push, an extension skip) must not advance the cursor. The server advanced
      // *its* cursor when it emitted this push, so claiming the seq made the lost
      // rows look delivered forever: the pane kept the pre-push rows and only a
      // reload (fresh full snapshot) showed the answer. Leaving `lastSeq` behind
      // makes the next push read as a seq gap, which already forces a full resync.
      if (applied?.skipped) {
        this._heal("push snapshot skipped without rendering");
        return;
      }
      // `applySnapshot` already performed a full handshake for this log-guid reset;
      // keep its new seq_base instead of overwriting it with this stale push seq.
      if (applied?.resynced) return;
      // Advance the cursor only AFTER the snapshot applied. Advancing first meant
      // a throwing applySnapshot left the client claiming a seq it never painted,
      // so the next push looked in-order and was merged onto stale state.
      if (incomingSeq !== null) this.lastSeq = incomingSeq;
      if (!stateSocket.isConnected()) return;
      const wasProgressActive = this._lastProgressActive;
      this._lastProgressActive = !!data.snapshot?.log_progress_active;
      if (data.snapshot?.context) this._lastContext = data.snapshot.context;
      try {
        const rows = data.snapshot?.logs || [];
        for (let index = rows.length - 1; index >= 0; index -= 1) {
          const row = rows[index];
          if (row?.type !== "response") continue;
          const body = String(row.content || "").trim();
          if (body) {
            this._lastResponseText = body;
            this._lastResponseKey = getMessageCacheKey(row) || "";
            break;
          }
        }
      } catch (_error) {}
      if (!this._lastProgressActive) {
        void this._verifyAnswerRendered();
        // Only the true→false transition is a turn end. Scheduling on every
        // progress-inactive push (sidebar/notification pushes from any chat) made
        // the settle run continuously: one HTTP poll per second and, whenever the
        // tail test was unhappy, a full render-state reset — the pane visibly
        // "reloaded" over and over.
        if (wasProgressActive) this._scheduleSettleFinalAnswer();
      }
      this._setMode(SYNC_MODES.HEALTHY, "push applied");
      await this._flushPendingReconnectToast();
    }
  },
};

const store = createStore("sync", model);

export { store, SYNC_MODES };

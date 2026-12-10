import { createStore } from "/js/AlpineStore.js";
import { callJsonApi } from "/js/api.js";
import {
  sendJsonData,
  getContext,
  setContext,
  toastFetchError,
  toast,
  justToast,
  getConnectionStatus,
} from "/index.js";
import { store as notificationStore, toastFrontendNotice } from "/components/notifications/notification-store.js";
import { store as sidebarStore } from "/components/sidebar/sidebar-store.js";
import { store as tasksStore } from "/plugins/_scheduler/webui/sidebar/tasks-store.js";
import { store as syncStore } from "/components/sync/sync-store.js";
import { store as chatInputStore } from "/components/chat/input/input-store.js";
import { store as modelGateStore } from "/components/chat/model-gate-store.js";

const model = {
  contexts: [],
  contextsJson: "",
  selected: "",
  selectedContext: null,
  loggedIn: false,
  expandedParents: {},
  deletedContextIds: {},

  // Sidebar order is recency, not creation: a chat moves to the top when a turn
  // runs in it. `last_message` is the server's serialized activity stamp; chats
  // that never ran a turn (or carry the epoch fallback) use `created_at`.
  // Mixed-offset ISO strings and numeric stamps both occur, so compare parsed
  // instants — a plain subtraction is a silent no-op on ISO strings.
  compareNewestFirst(left, right) {
    const instant = (value) => {
      if (typeof value === "number") {
        return Number.isFinite(value) && value > 0 ? value : 0;
      }
      if (typeof value !== "string" || !value.trim()) return 0;
      const parsed = Date.parse(value);
      return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
    };
    // Array.prototype.sort is stable, so equal keys keep their incoming order.
    const key = (row) => instant(row?.last_message) || instant(row?.created_at);
    return key(right) - key(left);
  },

  // for convenience
  getSelectedChatId() {
    return this.selected;
  },

  getSelectedContext(){
    return this.selectedContext;
  },

  // Expand/collapse intent survives reloads and restarts: the persisted map is
  // the single source of truth and the chevron is the only writer. Auto-expansion
  // is intentionally absent, so nothing can reopen a list the user closed.
  readExpandedStorage() {
    if (typeof localStorage === "undefined") return {};
    const read = (key) => {
      try {
        const raw = localStorage.getItem(key);
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        return parsed && typeof parsed === "object" && !Array.isArray(parsed)
          ? parsed
          : null;
      } catch {
        return null;
      }
    };
    const current = read("a0:chat-tree-expanded:v3");
    if (current) {
      const map = {};
      for (const [id, value] of Object.entries(current)) {
        if (id) map[id] = value === true;
      }
      return map;
    }
    // Older revisions recorded plugin/selection auto-expansion as `true`, which is
    // why every subagent list came back open. Only an explicit `false` records a
    // user decision, so that is all the migration carries over.
    const map = {};
    for (const legacyKey of ["a0:chat-tree-expanded:v2", "a0:chat-tree-expanded"]) {
      const legacy = read(legacyKey);
      if (!legacy) continue;
      for (const [id, value] of Object.entries(legacy)) {
        if (id && value === false) map[id] = false;
      }
      // v2 is authoritative when present; otherwise fall through to v1.
      break;
    }
    return map;
  },

  saveExpandedStorage() {
    if (typeof localStorage === "undefined") return;
    const map = {};
    for (const [id, value] of Object.entries(this.expandedParents || {})) {
      if (id) map[id] = value === true;
    }
    try {
      localStorage.setItem("a0:chat-tree-expanded:v3", JSON.stringify(map));
    } catch {
      // Storage disabled or full: expansion still works for this session.
    }
  },

  // Relative ages ("12s", "5m") are computed from `Date.now()`, which Alpine
  // cannot observe: an `x-text="ageText(context)"` binding was evaluated once and
  // then froze until the row's own data changed. A coarse reactive tick makes the
  // binding re-evaluate without rebuilding the row list.
  ageTick: 0,
  _clockTimer: null,
  AGE_TICK_MS: 15000,

  startAgeClock() {
    if (this._clockTimer || typeof setInterval !== "function") return;
    this._clockTimer = setInterval(() => {
      // A hidden tab needs no age refresh; skipping the write also skips the
      // digest that would otherwise re-evaluate every visible row.
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      this.ageTick += 1;
    }, this.AGE_TICK_MS);
    this._clockTimer?.unref?.();
  },

  init() {
    this.startAgeClock();
    this.expandedParents = this.readExpandedStorage();
    this.logTreeEvent("init", "", {
      persisted: Object.keys(this.expandedParents).length,
      open: Object.values(this.expandedParents).filter((value) => value === true).length,
    });
    this.loggedIn = Boolean(window.runtimeInfo && window.runtimeInfo.loggedIn);

    // URL parameter takes priority (e.g. ?ctxid=abc from "open in new window")
    const urlParams = new URL(window.location.href).searchParams;
    const urlCtxId = urlParams.get("ctxid");
    if (urlCtxId) {
      const cleanUrl = new URL(window.location.href);
      cleanUrl.searchParams.delete("ctxid");
      window.history.replaceState({}, "", cleanUrl);
      this.selectChat(urlCtxId);
      return;
    }

    // Initialize from sessionStorage
    const lastSelectedChat = sessionStorage.getItem("lastSelectedChat");
    if (lastSelectedChat) {
      this.selectChat(lastSelectedChat);
    }
  },

  // Update contexts from sync snapshots
  applyContexts(contextsList) {
    const t0 = typeof performance !== "undefined" ? performance.now() : 0;
    try {
      return this._applyContexts(contextsList, t0);
    } finally {
      if (t0) {
        const ms = Math.round(performance.now() - t0);
        this._lastApplyMs = ms;
        if (ms > 200) {
          this.logTreeEvent("apply-slow", "", {
            ms,
            rows: (this.contexts || []).length,
            open: Object.keys(this.expandedParents || {}).filter(
              (key) => this.expandedParents[key] === true,
            ).length,
          });
        }
      }
    }
  },

  _applyContexts(contextsList, t0) {
    const incomingContexts = Array.isArray(contextsList) ? contextsList : [];

    // Sort by created_at time (newer first)
    const nextContexts = incomingContexts
      .filter((context) => !this.deletedContextIds[context?.id])
      .sort(this.compareNewestFirst);
    const contextsJson = JSON.stringify(nextContexts);
    if (contextsJson !== this.contextsJson) {
      this.contextsJson = contextsJson;
      const sameRows =
        nextContexts.length === this.contexts.length &&
        nextContexts.every((context, index) => context?.id === this.contexts[index]?.id);

      if (sameRows) {
        nextContexts.forEach((context, index) => {
          const current = this.contexts[index];
          if (JSON.stringify(current) === JSON.stringify(context)) return;
          Object.keys(current).forEach((key) => {
            if (!(key in context)) delete current[key];
          });
          Object.assign(current, context);
        });
      } else {
        this.contexts = nextContexts;
      }
      // Rebuild in the same place the contexts change: state pushes arrive many
      // times per second, but the sort only runs when the row set really changed.
      this.refreshChatRows();
    }

    // Keep selectedContext in sync when the currently selected context's
    // metadata changes (e.g. project activation/deactivation).
    if (this.selected) {
      const selectedId = this.selected;
      const updated = this.contexts.find((ctx) => ctx.id === selectedId);
      if (updated) {
        if (this.selectedContext !== updated) this.selectedContext = updated;
      }
    }

  },

  // Chat rows are grouped by parent once per serialized-contexts change, never per
  // row binding: `hasChildren()` runs three times per row and `childContexts()` once
  // per expanded row, so scanning the full list there was O(rows^2) — 344 chats meant
  // ~355k iterations per Alpine digest and per age tick.
  topContexts: [],
  childRowsByParent: Object.create(null),
  _lastTopRows: null,

  /**
   * Rebuild the materialized row lists: the top-level list the sidebar iterates and
   * the parent→children map `hasChildren()`/`childContexts()` read. Called from
   * `_applyContexts`, the delete paths, and an `x-effect` in the list template, so
   * plugin row sorts (pins, folder order, filters) stay reactive.
   */
  refreshChatRows() {
    // Read the ordering version so an `x-effect` refresh re-runs when a drag
    // reorder changes order data without changing any context (a0_chat_actions
    // bumps it via `bumpRowOrderVersion()`).
    void sidebarStore.rowOrderVersion;
    const top = [];
    const byParent = Object.create(null);
    for (const context of this.contexts || []) {
      const parentId = context?.parent_context_id;
      if (!parentId) top.push(context);
      else (byParent[parentId] || (byParent[parentId] = [])).push(context);
    }
    const sortedTop = sidebarStore.sortRows("chat", top);
    if (!this._sameRowList(this._lastTopRows, sortedTop)) {
      this._lastTopRows = sortedTop;
      this.topContexts = sortedTop;
    }
    for (const parentId of Object.keys(byParent)) {
      byParent[parentId] = sidebarStore.sortRows("chat", byParent[parentId]);
    }
    if (!this._sameChildRows(this.childRowsByParent, byParent)) {
      this.childRowsByParent = byParent;
    }
    return this.topContexts;
  },

  _sameRowList(left, right) {
    if (!Array.isArray(left) || left.length !== right.length) return false;
    for (let i = 0; i < right.length; i++) {
      if (left[i] !== right[i]) return false;
    }
    return true;
  },

  _sameChildRows(left, right) {
    const leftKeys = Object.keys(left || {});
    const rightKeys = Object.keys(right || {});
    if (leftKeys.length !== rightKeys.length) return false;
    return rightKeys.every((key) => this._sameRowList(left[key], right[key]));
  },

  // Kept for plugin views (`_sidebar_folders`, `a0_shortcuts`) that ask the store
  // directly. Those callers used to get a fresh array they could sort or filter.
  topLevelContexts() {
    return [...this.refreshChatRows()];
  },

  childContexts(parentId) {
    const rows = this.childRowsByParent[parentId];
    return rows ? [...rows] : [];
  },

  hasChildren(parentId) {
    const rows = this.childRowsByParent[parentId];
    return Boolean(rows && rows.length);
  },

  isExpanded(parentId) {
    return Boolean(this.expandedParents?.[parentId]);
  },

  toggleChildren(parentId) {
    if (!parentId || !this.hasChildren(parentId)) return;
    const next = !this.expandedParents?.[parentId];
    this.expandedParents = {
      ...this.expandedParents,
      [parentId]: next,
    };
    this.saveExpandedStorage();
    this.logTreeEvent("toggle", parentId, { expanded: next });
  },

  /**
   * Append one decision to usr/logs/ui-debug.log (server-gated by
   * A0_UI_DEBUG_LOG). Fire and forget: the tree must never wait on a debug write.
   */
  logTreeEvent(action, parentId, detail = {}) {
    try {
      const payload = {
        events: [
          {
            ts: Date.now(),
            source: "chats-store",
            action,
            id: parentId || "",
            detail: JSON.stringify(detail).slice(0, 300),
            expanded: Object.keys(this.expandedParents || {}).filter(
              (key) => this.expandedParents[key] === true,
            ).length,
            count: (this.contexts || []).length,
          },
        ],
      };
      void sendJsonData("/api/ui_debug_log", payload).catch(() => {});
    } catch (_error) {
      // Debug logging must never break the sidebar.
    }
  },

  /** Compact age of the chat's last activity: 12s / 5m / 3h / 8d. */
  ageText(context) {
    // Read the tick so the binding stays reactive (see `startAgeClock`).
    void this.ageTick;
    const raw = context?.last_message || context?.created_at;
    if (!raw) return "";
    const stamp = typeof raw === "number" ? raw : Date.parse(raw);
    if (!Number.isFinite(stamp)) return "";
    const seconds = Math.max(0, Math.floor((Date.now() - stamp) / 1000));
    if (seconds < 60) return `${seconds}s`;
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}m`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours}h`;
    return `${Math.floor(hours / 24)}d`;
  },

  displayName(context) {
    if (!context) return "";
    return context.parent_context_label || context.name || `Chat #${context.no}`;
  },

  // Select a chat
  async selectChat(id) {
    // The row may still have a queued click while Alpine removes it.
    if (!id || this.deletedContextIds[id]) return;

    const currentContext = getContext();
    if (id === currentContext) {
      this.setSelected(id);
      return;
    }

    // Proceed with context selection
    setContext(id);

    // Update selection state (will also persist to localStorage)
    this.setSelected(id);

    // In push mode, context switching triggers a new `state_request` via setContext().
    // Keep polling only as a degraded-mode fallback.
    try {
      const mode = typeof syncStore.mode === "string" ? syncStore.mode : null;
      const shouldFallbackPoll = mode === "DEGRADED";
      if (shouldFallbackPoll && typeof globalThis.poll === "function") {
        globalThis.poll();
      }
    } catch (_e) {
      // no-op
    }
  },

  // Delete a chat
  async killChat(id) {
    if (!id) {
      console.error("No chat ID provided for deletion");
      return;
    }
    if (this.deletedContextIds[id]) return;

    const removedContext = this.contexts.find((context) => context.id === id);
    const deletingSelectedContext = this.selected === id || getContext() === id;

    // Remove first, before selecting the fallback chat. Alpine batches both
    // state changes into one render so the old row cannot remain above the new
    // selection while the HTTP request is in flight.
    this.deletedContextIds = { ...this.deletedContextIds, [id]: true };
    this.contexts = this.contexts.filter((context) => context.id !== id);
    // `contextsJson` is only rewritten by `_applyContexts`, so the materialized
    // row lists must be refreshed here by hand.
    this.refreshChatRows();

    try {
      // Switch to another context if deleting current
      if (deletingSelectedContext) {
        await this.switchFromContext(id);
      }

      // Delete the chat on the server
      await sendJsonData("/chat_remove", { context: id });

      // Show success notification
      justToast("Chat deleted successfully", "success", 1000, "chat-removal");
    } catch (e) {
      const deletedContextIds = { ...this.deletedContextIds };
      delete deletedContextIds[id];
      this.deletedContextIds = deletedContextIds;

      // Roll back the optimistic row removal without disturbing any chat the
      // user selected while the request was pending.
      if (removedContext && !this.contexts.some((context) => context.id === id)) {
        this.contexts = [...this.contexts, removedContext].sort(
          this.compareNewestFirst,
        );
        this.refreshChatRows();
      }

      console.error("Error deleting chat:", e);
      toastFetchError("Error deleting chat", e);
    }
  },

  // Switch from a context that's being deleted
  async switchFromContext(id) {
    // Find an alternate chat to switch to
    let alternateChat = null;
    for (let i = 0; i < this.contexts.length; i++) {
      if (this.contexts[i].id !== id) {
        alternateChat = this.contexts[i];
        break;
      }
    }

    if (alternateChat) {
      await this.selectChat(alternateChat.id);
    } else {
      // If no other chats, create a new empty context
      this.deselectChat();
      //await this.newChat();
    }
  },

  // Reset current chat
  async resetChat(ctxid = null) {
    try {
      const context = ctxid || this.selected || getContext();
      await sendJsonData("/chat_reset", {
        context
      });
      modelGateStore.resetContext(context);

      // Increment reset counter
      if (typeof globalThis.resetCounter === 'number') {
        globalThis.resetCounter = globalThis.resetCounter + 1;
      }      
    } catch (e) {
      toastFetchError("Error resetting chat", e);
    }
  },

  // Create new chat
  async newChat(projectName = undefined) {
    try {

      // first create a new chat on the backend
      const response = await sendJsonData("/chat_create", {
        current_context: this.selected,
        ...(projectName !== undefined ? { project_name: projectName } : {}),
      });

      if (response.ok) {
        await this.selectChat(response.ctxid);
        document.dispatchEvent(new CustomEvent("chat-created", { detail: { ctxid: response.ctxid } }));
        return response.ctxid;
      }

    } catch (e) {
      toastFetchError("Error creating new chat", e);
    }
    return null;
  },

  deselectChat(){
    globalThis.deselectChat(); //TODO move here
  },

  // Smoothly scroll the chats list to top if present
  _scrollChatsToTop() {
    const listEl = document.querySelector('#chats-section .chats-config-list');
    if (!listEl) return; // no-op if not in DOM
    listEl.scrollTo({ top: 0, behavior: 'smooth' });
  },

  // Load chats from files
  async loadChats() {
    try {
      const fileContents = await this.readJsonFiles();
      if (!fileContents.length) return;
      const response = await sendJsonData("/chat_load", { chats: fileContents });

      if (!response) {
        toast("No response returned.", "error");
      } else {
        // Set context to first loaded chat
        if (response.ctxids?.[0]) {
          setContext(response.ctxids[0]);
        }
        toast("Chats loaded.", "success");
      }
    } catch (e) {
      toastFetchError("Error loading chats", e);
    }
  },

  // Save the supplied chat, or the current chat when omitted
  async saveChat(ctxid = null) {
    try {
      const context = ctxid || this.selected || getContext();
      const response = await sendJsonData("/chat_export", { ctxid: context });

      if (!response) {
        toast("No response returned.", "error");
      } else {
        this.downloadFile(response.ctxid + ".json", response.content);
        toast("Chat file downloaded.", "success");
      }
    } catch (e) {
      toastFetchError("Error saving chat", e);
    }
  },

  // Helper: read JSON files
  readJsonFiles() {
    return new Promise((resolve, reject) => {
      const input = document.createElement("input");
      input.type = "file";
      input.accept = ".json";
      input.multiple = true;
      input.oncancel = () => resolve([]);

      input.click();

      input.onchange = async () => {
        const files = input.files;
        if (!files.length) {
          resolve([]);
          return;
        }

        const filePromises = Array.from(files).map((file) => {
          return new Promise((fileResolve, fileReject) => {
            const reader = new FileReader();
            reader.onload = () => fileResolve(reader.result);
            reader.onerror = fileReject;
            reader.readAsText(file);
          });
        });

        try {
          const fileContents = await Promise.all(filePromises);
          resolve(fileContents);
        } catch (error) {
          reject(error);
        }
      };
    });
  },

  // Helper: download file
  downloadFile(filename, content) {
    const blob = new Blob([content], { type: "application/json" });
    const link = document.createElement("a");
    const url = URL.createObjectURL(blob);
    link.href = url;
    link.download = filename;
    link.click();

    setTimeout(() => {
      URL.revokeObjectURL(url);
    }, 0);
  },

  // Check if context exists
  contains(contextId) {
    return this.contexts.some((ctx) => ctx.id === contextId);
  },

  // Get first context ID
  firstId() {
    return this.contexts.length > 0 ? this.contexts[0].id : null;
  },

  // Set selected context
  setSelected(contextId) {
    this.selected = contextId || "";
    this.selectedContext = this.contexts.find((ctx) => ctx.id === this.selected);
    // if not found in contexts, try to find in tasks < not nice, will need refactor later
    if(!this.selectedContext) this.selectedContext = tasksStore.tasks.find((ctx) => ctx.id === this.selected);
    if (this.selected) {
      sessionStorage.setItem("lastSelectedChat", this.selected);
    } else {
      sessionStorage.removeItem("lastSelectedChat");
    }
  },

  // Restart the backend
  async restart() {
    // Check connection status (avoid spamming requests when already disconnected)
    const connectionStatus = getConnectionStatus();
    if (connectionStatus === false) {
      await toastFrontendNotice(
        "error",
        "Backend disconnected, cannot restart.",
        "Restart Error",
      );
      return;
    }

    // Create a backend notification first so other tabs have a chance to show it
    // before the process is replaced.
    const notificationId = await notificationStore.info(
      "Restarting...",
      "System Restart",
      "",
      9999,
      "restart",
    );

    // Best-effort: wait briefly for the notification to arrive via state sync so
    // the initiating tab (and typically other tabs) renders the toast before restart.
    if (notificationId) {
      const deadline = Date.now() + 800;
      while (Date.now() < deadline) {
        try {
          
          const stack = Array.isArray(notificationStore.toastStack) ? notificationStore.toastStack : null;
          if (stack && stack.some((toast) => toast && toast.id === notificationId)) {
            break;
          }
        } catch (_err) {
          break;
        }
        await new Promise((resolve) => setTimeout(resolve, 25));
      }
    }

    // The restart endpoint usually drops the connection as the process is replaced.
    // Do not wait on /health - recovery is driven by WebSocket CSRF preflight + reconnect.
    try {
      await sendJsonData("/restart", {});
    } catch (_e) {
      // ignore
    }
  },

  async logout() {
    try {
      await callJsonApi("/logout", {});
    } catch (_e) {
      // ignore
    }

    try {
      sessionStorage.removeItem("lastSelectedChat");
      sessionStorage.removeItem("lastSelectedTask");
    } catch (_e) {
      // ignore
    }

    try {
      window.location.reload();
    } catch (_e) {
      // ignore
    }
  }
};

const store = createStore("chats", model);

export { store };

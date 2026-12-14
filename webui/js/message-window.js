const DEFAULT_INITIAL_LIMIT = 60;
const DEFAULT_PAGE_SIZE = 60;
const DEFAULT_MAX_WINDOW = DEFAULT_PAGE_SIZE * 2;

function compareRecords(a, b) {
  const aNo = getRecordOrder(a.message);
  const bNo = getRecordOrder(b.message);
  return aNo - bNo || a.sequence - b.sequence;
}

function getRecordOrder(message) {
  const rawNo = message?.no;
  return rawNo !== undefined && rawNo !== null && Number.isFinite(Number(rawNo))
    ? Number(rawNo)
    : Number.MAX_SAFE_INTEGER;
}

export function getMessageCacheKey(message) {
  const id = message?.id;
  if (id !== undefined && id !== null && String(id) !== "") {
    // A root agent's final GEN record and its response intentionally share an
    // id, but they are separate log entries and both must survive replay.
    // Including the type still lets optimistic user messages merge with their
    // backend update while keeping that GEN/response pair distinct.
    const type = String(message?.type || "unknown");
    return `id:${String(id)}:type:${type}`;
  }

  const no = message?.no;
  if (no !== undefined && no !== null && String(no) !== "") {
    return `no:${String(no)}`;
  }

  return null;
}

export const PROCESS_STEP_TYPES = new Set([
  "agent",
  "tool",
  "mcp",
  "subagent",
  "info",
]);

const TURN_STOP_MARKER = /Agent process stopped/;
const TURN_STATES = new Set(["running", "completed", "stopped", "ended"]);
const TURN_SUMMARY_PENDING_LIMIT = 512;

function timestampValue(value) {
  const number = Number(value);
  return Number.isFinite(number) && number > 0 ? number : null;
}

/**
 * Normalise a server turn summary. Accepts the wire shape
 * `{steps,start,end,state,user_no,key,version}` and the camelCase shape this
 * module writes back onto a cached user row's `kvps.turn_summary`.
 */
export function normalizeTurnSummary(raw) {
  if (!raw || typeof raw !== "object") return null;
  const steps = Number(raw.steps);
  if (!Number.isFinite(steps) || steps < 0) return null;
  const rawNo = raw.user_no ?? raw.userNo;
  // Normalize absent/empty before Number(): Number("") is 0.
  const userNo = rawNo !== undefined && rawNo !== null && String(rawNo).trim() !== "" &&
      Number.isFinite(Number(rawNo))
    ? Number(rawNo)
    : null;
  const key = typeof raw.key === "string" && raw.key ? raw.key : null;
  if (!key && userNo === null) return null;
  const state = TURN_STATES.has(String(raw.state || "")) ? String(raw.state) : null;
  const versionRaw = Number(raw.version);
  const warningRaw = Number(raw.warning_steps ?? raw.warningSteps);
  const infoRaw = Number(raw.info_steps ?? raw.infoSteps);
  return {
    key,
    userNo,
    start: timestampValue(raw.start),
    end: timestampValue(raw.end),
    last: timestampValue(raw.last),
    steps: Math.floor(steps),
    warningSteps: Number.isFinite(warningRaw) && warningRaw >= 0 ? Math.floor(warningRaw) : 0,
    infoSteps: Number.isFinite(infoRaw) && infoRaw >= 0 ? Math.floor(infoRaw) : 0,
    state,
    version: Number.isFinite(versionRaw) && versionRaw >= 0 ? versionRaw : 0,
  };
}

/**
 * Merge two summaries of the SAME turn without ever losing progress: steps and
 * terminal end are monotonic, the raw start is immutable, and the terminal
 * state comes from the newest server version so a stale delta cannot latch a
 * turn terminal or reopen a closed one. `null` end means "still running".
 */
export function mergeTurnSummary(current, incoming) {
  if (!current) return incoming;
  if (!incoming) return current;
  const currentVersion = current.version || 0;
  const incomingVersion = incoming.version || 0;
  return {
    key: incoming.key || current.key,
    userNo: incoming.userNo ?? current.userNo,
    start: current.start ?? incoming.start,
    end: current.end !== null && incoming.end !== null
      ? Math.max(current.end, incoming.end)
      : current.end ?? incoming.end,
    last: current.last !== null && incoming.last !== null
      ? Math.max(current.last, incoming.last)
      : current.last ?? incoming.last ?? null,
    steps: Math.max(current.steps, incoming.steps),
    warningSteps: Math.max(current.warningSteps || 0, incoming.warningSteps || 0),
    infoSteps: Math.max(current.infoSteps || 0, incoming.infoSteps || 0),
    state: incomingVersion >= currentVersion
      ? incoming.state ?? current.state
      : current.state ?? incoming.state,
    version: Math.max(currentVersion, incomingVersion),
  };
}

function summaryIdentity(summary) {
  return summary?.key || (summary?.userNo !== null && summary?.userNo !== undefined
    ? `no:${summary.userNo}`
    : null);
}

function collectTurnSummaries(messages) {
  const byKey = new Map();
  const byNo = new Map();
  let latest = null;
  const add = (raw) => {
    const summary = normalizeTurnSummary(raw);
    if (!summary) return;
    if (summary.key) byKey.set(summary.key, mergeTurnSummary(byKey.get(summary.key), summary));
    if (summary.userNo !== null && summary.userNo !== undefined) {
      byNo.set(summary.userNo, mergeTurnSummary(byNo.get(summary.userNo), summary));
    }
    if (!latest || summary.version >= latest.version) latest = summary;
  };
  for (const message of messages) {
    if (!message || typeof message !== "object") continue;
    if (message.turn_summary) add(message.turn_summary);
    const kvpsSummary = message.kvps?.turn_summary;
    if (kvpsSummary) add(kvpsSummary);
  }
  return { byKey, byNo, latest };
}

// Latest server summary from a liveness-only snapshot (same log_version, no log
// rows). classify consults it for the newest turn only; index.js clears it on a
// chat switch, a guid reset, or an explicit null summary.
let _activeTurnSummary = null;

export function setActiveTurnSummary(raw) {
  const summary = normalizeTurnSummary(raw);
  if (!summary) return null;
  const current = _activeTurnSummary;
  if (current && summaryIdentity(current) === summaryIdentity(summary)) {
    _activeTurnSummary = mergeTurnSummary(current, summary);
  } else if (!current || summary.version >= current.version) {
    _activeTurnSummary = summary;
  }
  return _activeTurnSummary;
}

export function getActiveTurnSummary() {
  return _activeTurnSummary;
}

export function clearActiveTurnSummary() {
  _activeTurnSummary = null;
}

function summaryMatchesUser(summary, user) {
  if (!summary || !user) return false;
  const key = getMessageCacheKey(user);
  if (summary.key && key && summary.key === key) return true;
  const no = Number(user.no);
  return summary.userNo !== null && summary.userNo !== undefined &&
    Number.isFinite(no) && summary.userNo === no;
}

function activeSummaryMatchesContinuation(summary, messages, indices) {
  if (!summary) return false;
  const firstNo = Number(messages[indices[0]]?.no);
  if (!Number.isFinite(firstNo)) return false;
  return summary.userNo === null || summary.userNo === undefined ||
    summary.userNo < firstNo;
}

function hasUpcomingProcessStep(messages, startIndex, processStepTypes) {
  for (let index = startIndex + 1; index < messages.length; index++) {
    const message = messages[index];
    const type = String(message?.type || "");
    if (type === "util") continue;
    if (processStepTypes.has(type)) return true;
    if (type === "warning" || type === "rate_limit") return true;
    if (type === "response" && Number(message?.agentno || 0) > 0) {
      return true;
    }
    return false;
  }
  return false;
}

/**
 * Classifies raw log entries into the same logical units that the message DOM
 * renderer creates. Window boundaries use these units so plugin-backed steps
 * such as code execution cannot split an otherwise contiguous process group.
 */
export function classifyMessageRenderUnits(messages = [], processStepTypes = PROCESS_STEP_TYPES) {
  const units = new Array(messages.length);
  let activeGroup = null;
  let turnFinalized = false;

  const startGroup = (message, index) => {
    // Each run gets its own stable identity from its FIRST row. Reusing a raw
    // id let two disjoint runs whose first rows shared an id resolve to the same
    // group (and DOM key). The absolute log `no` keeps the key stable across
    // appends and distinct across rows; index is only a fallback for synthetic
    // rows with no ordinal.
    const identity = getMessageCacheKey(message) || "row";
    const ordinal = message?.no !== undefined && message?.no !== null &&
        String(message.no) !== ""
      ? String(message.no)
      : String(index);
    const key = `${identity}:${ordinal}`;
    return { id: key, key: `process:${key}` };
  };
  const standaloneUnit = (message, index, { afterFinal = false } = {}) => ({
    key: `entry:${getMessageCacheKey(message) || index}`,
    group: null,
    isStep: false,
    turn: null,
    // Structural only: after a true final answer these rows must stay visible
    // (warnings/errors/tool results/plugin steps). No generic hide tag is
    // fabricated; ordinary utility visibility still follows showUtils.
    ...(afterFinal ? { afterFinal: true } : {}),
  });
  const activeGroupUnit = (message, index) => {
    activeGroup ||= startGroup(message, index);
    return { key: activeGroup.key, group: activeGroup, isStep: true, turn: null };
  };

  for (let index = 0; index < messages.length; index++) {
    const message = messages[index] || {};
    const type = String(message?.type || "");
    const kvps = message?.kvps || {};
    const agentNo = Number(message?.agentno || 0);

    if (type === "user") {
      activeGroup = null;
      turnFinalized = false;
      units[index] = standaloneUnit(message, index);
      continue;
    }

    if (type === "response" && agentNo === 0) {
      // Every root response is standalone and cuts the run: commentary stays in
      // its own bubble, and a true final answer (`response_completed_at`) makes
      // every later artifact post-final. A mid-commentary `kvps.finished` is NOT
      // completion; only the completed-at marker is authoritative.
      activeGroup = null;
      units[index] = standaloneUnit(message, index);
      if (kvps.response_completed_at !== undefined && kvps.response_completed_at !== null) {
        turnFinalized = true;
      }
      continue;
    }

    if (type === "info" && kvps.finished &&
        TURN_STOP_MARKER.test(String(message?.content || ""))) {
      // Source-authoritative stop marker: it still finalizes the turn even when
      // it arrives after the final answer. Keep it as the last step of an open
      // run only when the turn is not already finalized; never manufacture a
      // run around it.
      const stopUnit = turnFinalized
        ? standaloneUnit(message, index, { afterFinal: true })
        : activeGroup && processStepTypes.has(type)
        ? { key: activeGroup.key, group: activeGroup, isStep: true, turn: null }
        : standaloneUnit(message, index);
      stopUnit.terminal = true;
      units[index] = stopUnit;
      activeGroup = null;
      turnFinalized = true;
      continue;
    }

    if (turnFinalized) {
      // Anything after the true final answer stays standalone so it opens no
      // new status or disclosure. It is NOT hidden: the renderer decides normal
      // visibility (substantive rows stay visible; utilities follow showUtils).
      activeGroup = null;
      units[index] = standaloneUnit(message, index, { afterFinal: true });
      continue;
    }

    if (processStepTypes.has(type)) {
      units[index] = activeGroupUnit(message, index);
      continue;
    }

    if (type === "util") {
      if (activeGroup || hasUpcomingProcessStep(messages, index, processStepTypes)) {
        units[index] = activeGroupUnit(message, index);
      } else {
        activeGroup = null;
        units[index] = standaloneUnit(message, index);
      }
      continue;
    }

    if (type === "response" && agentNo > 0) {
      units[index] = activeGroupUnit(message, index);
      continue;
    }

    if ((type === "warning" || type === "rate_limit") && activeGroup) {
      units[index] = { key: activeGroup.key, group: activeGroup, isStep: true, turn: null };
      continue;
    }

    activeGroup = null;
    units[index] = standaloneUnit(message, index);
  }

  // Turn metadata is computed over the whole supplied log (the MessageWindow
  // cache), never over the rendered slice, and max-merged with the server's
  // bounded per-user summary so a partial replay window still reports the whole
  // turn's semantic step count and raw start/end.
  const summaries = collectTurnSummaries(messages);
  const ranges = [];
  let range = { user: null, indices: [] };
  messages.forEach((message, index) => {
    if (String(message?.type || "") === "user") {
      ranges.push(range);
      range = { user: message, indices: [] };
    }
    range.indices.push(index);
  });
  ranges.push(range);
  if (ranges.length && !ranges[0].indices.length) ranges.shift();

  ranges.forEach((current, rangeIndex) => {
    const isLast = rangeIndex === ranges.length - 1;
    let agentCount = 0;
    let toolCount = 0;
    let firstTimestamp = null;
    let lastTimestamp = null;
    let completedAt = null;
    let stoppedAt = null;
    let warningCount = 0;
    let infoCount = 0;
    for (const index of current.indices) {
      const message = messages[index];
      const unit = units[index];
      if (!message) continue;
      const type = String(message.type || "");
      const timestamp = timestampValue(message.timestamp);
      if (timestamp !== null) {
        if (firstTimestamp === null || timestamp < firstTimestamp) firstTimestamp = timestamp;
        if (lastTimestamp === null || timestamp > lastTimestamp) lastTimestamp = timestamp;
      }
      if (unit.afterFinal || unit.terminal) {
        // No count inflation from rows logged after (or as) the true terminal.
      } else if (type === "agent") agentCount += 1;
      else if (type === "warning") warningCount += 1;
      else if (type === "info") infoCount += 1;
      else if (unit.isStep &&
          !["agent", "info", "util", "warning", "rate_limit", "response"].includes(type)) {
        toolCount += 1;
      }
      const kvps = message.kvps || {};
      if (type === "response" && Number(message.agentno || 0) === 0 &&
          kvps.response_completed_at !== undefined && kvps.response_completed_at !== null) {
        const completed = timestampValue(kvps.response_completed_at);
        if (completed !== null) completedAt = Math.max(completedAt ?? completed, completed);
      }
      if (type === "info" && kvps.finished &&
          TURN_STOP_MARKER.test(String(message.content || ""))) {
        const stopped = timestampValue(message.timestamp);
        if (stopped !== null) stoppedAt = Math.max(stoppedAt ?? stopped, stopped);
      }
      const stoppedMeta = timestampValue(kvps.turn_stopped_at);
      if (stoppedMeta !== null) stoppedAt = Math.max(stoppedAt ?? stoppedMeta, stoppedMeta);
    }

    let summary = null;
    if (current.user) {
      const key = getMessageCacheKey(current.user);
      const no = Number(current.user.no);
      if (key) summary = mergeTurnSummary(summary, summaries.byKey.get(key));
      if (Number.isFinite(no)) summary = mergeTurnSummary(summary, summaries.byNo.get(no));
      if (summaryMatchesUser(_activeTurnSummary, current.user)) {
        summary = mergeTurnSummary(summary, _activeTurnSummary);
      }
    } else if (isLast) {
      summary = mergeTurnSummary(summary, summaries.latest);
      if (activeSummaryMatchesContinuation(_activeTurnSummary, messages, current.indices)) {
        summary = mergeTurnSummary(summary, _activeTurnSummary);
      }
    }

    let state = summary?.state || null;
    if (stoppedAt !== null) state = "stopped";
    else if (!state) state = completedAt !== null ? "completed" : isLast ? "running" : "ended";
    else if (state === "ended" && completedAt !== null) state = "completed";

    let end = null;
    if (stoppedAt !== null) end = stoppedAt;
    else if (summary?.end !== null && summary?.end !== undefined) end = summary.end;
    else if (completedAt !== null) end = completedAt;
    else end = lastTimestamp;

    const start = timestampValue(current.user?.timestamp) ?? summary?.start ?? firstTimestamp;
    const localSteps = Math.max(toolCount, agentCount - 1, 0);
    const steps = Math.max(localSteps, summary?.steps ?? 0);
    const partial = !current.user || Boolean(summary && summary.steps > localSteps);
    const last = Math.max(lastTimestamp ?? 0, summary?.last ?? 0) || null;
    const turn = {
      key: current.user
        ? getMessageCacheKey(current.user)
        : isLast ? summary?.key ?? null : null,
      userNo: current.user
        ? (Number.isFinite(Number(current.user.no)) ? Number(current.user.no) : null)
        : isLast ? summary?.userNo ?? null : null,
      current: isLast,
      start,
      end,
      last,
      steps,
      warningSteps: Math.max(warningCount, summary?.warningSteps ?? 0),
      infoSteps: Math.max(infoCount, summary?.infoSteps ?? 0),
      partial,
      stepsExact: Boolean(summary) || !partial,
      final: completedAt !== null || summary?.state === "completed",
      completed: state === "completed",
      stopped: state === "stopped",
      state,
    };
    for (const index of current.indices) {
      if (units[index]) units[index].turn = turn;
    }
  });

  return units;
}

/**
 * Keeps the complete raw log in JavaScript while exposing a bounded contiguous
 * slice for DOM rendering. The class deliberately has no DOM dependencies so
 * window selection can be tested independently from message handlers.
 */
export class MessageWindow {
  constructor({
    initialLimit = DEFAULT_INITIAL_LIMIT,
    pageSize = DEFAULT_PAGE_SIZE,
    maxWindow = DEFAULT_MAX_WINDOW,
    getUnitKeys = null,
  } = {}) {
    this.initialLimit = Math.max(1, initialLimit);
    this.pageSize = Math.max(1, pageSize);
    this.maxWindow = Math.max(this.initialLimit, maxWindow);
    this.getUnitKeys = typeof getUnitKeys === "function" ? getUnitKeys : null;
    this._turnSummaries = new Map();
    this.reset([]);
  }

  reset(messages = []) {
    this._recordsByKey = new Map();
    this._indexByKey = new Map();
    this._records = [];
    this._recordsByNo = new Map();
    this._nextSequence = 0;
    this._nextAnonymous = 0;
    // A summary belongs to one chat/log identity; a guid reset or chat switch
    // drops every pending summary with the records it described.
    this._turnSummaries = new Map();
    this._turnSummariesByNo = new Map();
    this.start = 0;
    this.end = 0;
    this.merge(messages);
    this.showTail();
  }

  merge(messages = [], { followTail = true } = {}) {
    const previousStartKey = this._records[this.start]?.key || null;
    const previousEndKey = this._records[this.end - 1]?.key || null;
    const wasAtTail = followTail && this.end >= this._records.length;
    const addedKeys = new Set();
    const incomingSummaries = [];
    let requiresSort = false;

    for (const message of Array.isArray(messages) ? messages : []) {
      if (!message) continue;
      if (message.turn_summary) incomingSummaries.push(message.turn_summary);
      if (message.kvps?.turn_summary) incomingSummaries.push(message.kvps.turn_summary);
      const key = getMessageCacheKey(message) ||
        `anonymous:${this._nextAnonymous++}`;
      const existing = this._recordsByKey.get(key);
      if (existing) {
        requiresSort ||=
          getRecordOrder(existing.message) !== getRecordOrder(message);
        // Tool-only deltas never resend the user row; keep the authoritative
        // summary that already lives on the cached copy when an update omits it.
        if (!message.kvps?.turn_summary) {
          const previousSummary = existing.message?.kvps?.turn_summary;
          if (previousSummary) {
            message.kvps = { ...(message.kvps || {}), turn_summary: previousSummary };
          }
        }
        existing.message = message;
      } else {
        const record = {
          key,
          message,
          sequence: this._nextSequence++,
        };
        const previous = this._records[this._records.length - 1];
        if (previous && compareRecords(previous, record) > 0) {
          requiresSort = true;
        }
        this._recordsByKey.set(key, record);
        this._indexByKey.set(key, this._records.length);
        if (Number.isFinite(Number(message.no))) {
          this._recordsByNo.set(Number(message.no), record);
        }
        this._records.push(record);
        addedKeys.add(key);
      }
    }

    if (requiresSort) {
      this._records.sort(compareRecords);
      this._rebuildIndexes();
    }
    if (incomingSummaries.length) {
      for (const raw of incomingSummaries) this._storeTurnSummary(raw);
    }
    this._applyTurnSummaries(incomingSummaries, addedKeys);
    this._rebuildRenderUnits();

    if (!previousStartKey || !this._records.length) {
      this.showTail();
    } else if (wasAtTail) {
      const previousStart = this._indexOf(previousStartKey);
      this.start = previousStart >= 0
        ? previousStart
        : Math.max(0, this._records.length - this.initialLimit);
      this.end = this._records.length;
    } else {
      const previousStart = this._indexOf(previousStartKey);
      const previousEnd = this._indexOf(previousEndKey);
      this.start = previousStart >= 0 ? previousStart : this.start;
      this.end = previousEnd >= 0 ? previousEnd + 1 : this.end;
      this._clampBounds();
    }
    return addedKeys;
  }

  showTail(limit = this.initialLimit) {
    this.end = this._records.length;
    this.start = Math.max(0, this.end - Math.max(1, limit));
  }

  showHead() {
    this.start = 0;
    this.end = Math.min(this._records.length, this.initialLimit);
  }

  compactTailIfNeeded() {
    if (!this.isAtTail() || this.baseRenderedCount <= this.maxWindow) {
      return false;
    }
    this.end = this._records.length;
    this.start = Math.max(0, this.end - this.maxWindow);
    return true;
  }

  shiftOlder() {
    if (!this.hasOlder) return false;
    const previous = this._getVisibleBounds(this.start, this.end);
    let nextStart = Math.max(0, this.start - this.pageSize);
    let nextEnd = Math.min(this._records.length, nextStart + this.maxWindow);
    const next = this._getVisibleBounds(nextStart, nextEnd);
    if (
      next.start === previous.start &&
      next.end === previous.end &&
      previous.start > 0
    ) {
      nextStart = Math.max(0, previous.start - this.pageSize);
      nextEnd = Math.min(this._records.length, nextStart + this.maxWindow);
    }
    this.start = nextStart;
    this.end = nextEnd;
    this._clampBounds();
    return true;
  }

  shiftNewer() {
    if (!this.hasNewer) return false;
    const previous = this._getVisibleBounds(this.start, this.end);
    let nextEnd = Math.min(this._records.length, this.end + this.pageSize);
    let nextStart = Math.max(0, nextEnd - this.maxWindow);
    const next = this._getVisibleBounds(nextStart, nextEnd);
    if (
      next.start === previous.start &&
      next.end === previous.end &&
      previous.end < this._records.length
    ) {
      nextEnd = Math.min(
        this._records.length,
        previous.end + this.pageSize,
      );
      nextStart = Math.max(0, nextEnd - this.maxWindow);
    }
    this.start = nextStart;
    this.end = nextEnd;
    this._clampBounds();
    return true;
  }

  visibleMessages() {
    const bounds = this._getVisibleBounds(this.start, this.end);
    return this._records.slice(bounds.start, bounds.end).map((record) =>
      record.message
    );
  }

  isKeyVisible(key) {
    if (!key) return false;
    const index = this._indexOf(key);
    const bounds = this._getVisibleBounds(this.start, this.end);
    return index >= bounds.start && index < bounds.end;
  }

  isAtTail() {
    return this.visibleEnd >= this._records.length;
  }

  get size() {
    return this._records.length;
  }

  get messageTypes() {
    return new Set(this._records.map(({ message }) => String(message.type || "")));
  }

  get renderedCount() {
    return Math.max(0, this.visibleEnd - this.visibleStart);
  }

  get baseRenderedCount() {
    return Math.max(0, this.end - this.start);
  }

  get visibleStart() {
    return this._getVisibleBounds(this.start, this.end).start;
  }

  get visibleEnd() {
    return this._getVisibleBounds(this.start, this.end).end;
  }

  get hasOlder() {
    return this.visibleStart > 0;
  }

  get hasNewer() {
    return this.visibleEnd < this._records.length;
  }

  get olderCount() {
    return this.visibleStart;
  }

  get newerCount() {
    return Math.max(0, this._records.length - this.visibleEnd);
  }

  _indexOf(key) {
    if (!key) return -1;
    return this._indexByKey.get(key) ?? -1;
  }

  _storeTurnSummary(raw) {
    const summary = normalizeTurnSummary(raw);
    if (!summary) return null;
    const identity = summaryIdentity(summary);
    if (!identity) return null;
    const merged = mergeTurnSummary(this._turnSummaries.get(identity), summary);
    // Reinsert so the size cap evicts the least recently refreshed summary.
    this._turnSummaries.delete(identity);
    this._turnSummaries.set(identity, merged);
    if (merged.userNo !== null && merged.userNo !== undefined) {
      this._turnSummariesByNo.set(merged.userNo, merged);
    }
    if (this._turnSummaries.size > TURN_SUMMARY_PENDING_LIMIT) {
      const oldest = this._turnSummaries.keys().next().value;
      if (oldest !== undefined) {
        const evicted = this._turnSummaries.get(oldest);
        this._turnSummaries.delete(oldest);
        if (evicted && evicted.userNo !== null && evicted.userNo !== undefined &&
            this._turnSummariesByNo.get(evicted.userNo) === evicted) {
          this._turnSummariesByNo.delete(evicted.userNo);
        }
      }
    }
    return merged;
  }

  _summaryForUserMessage(message) {
    if (!message || String(message.type || "") !== "user") return null;
    let summary = null;
    const key = getMessageCacheKey(message);
    if (key) summary = mergeTurnSummary(summary, this._turnSummaries.get(key));
    const no = Number(message.no);
    if (Number.isFinite(no)) {
      summary = mergeTurnSummary(summary, this._turnSummariesByNo.get(no));
    }
    if (!summary) return null;
    const local = normalizeTurnSummary(message.kvps?.turn_summary);
    return mergeTurnSummary(local, summary);
  }

  _applyUserTurnSummary(record) {
    const summary = this._summaryForUserMessage(record.message);
    if (!summary) return;
    const existing = normalizeTurnSummary(record.message.kvps?.turn_summary);
    if (existing && existing.steps === summary.steps && existing.start === summary.start &&
        existing.end === summary.end && existing.state === summary.state &&
        existing.warningSteps === summary.warningSteps &&
        existing.infoSteps === summary.infoSteps && existing.last === summary.last &&
        existing.version === summary.version) {
      return;
    }
    record.message.kvps = { ...(record.message.kvps || {}), turn_summary: summary };
  }

  _applyTurnSummaries(incomingSummaries = [], addedKeys = new Set()) {
    // Only touch the user rows a summary can belong to (by key/no) or that were
    // just added; never rescan the retained history on every push.
    const targets = new Set();
    for (const raw of incomingSummaries) {
      const summary = normalizeTurnSummary(raw);
      if (!summary) continue;
      const record = (summary.key && this._recordsByKey.get(summary.key)) ||
        (summary.userNo !== null && summary.userNo !== undefined
          ? this._recordsByNo.get(summary.userNo)
          : null);
      if (record && String(record.message?.type || "") === "user") targets.add(record);
    }
    for (const key of addedKeys) {
      const record = this._recordsByKey.get(key);
      if (record && String(record.message?.type || "") === "user") targets.add(record);
    }
    for (const record of targets) this._applyUserTurnSummary(record);
  }

  _rebuildIndexes() {
    this._indexByKey.clear();
    this._recordsByNo.clear();
    this._records.forEach((record, index) => {
      this._indexByKey.set(record.key, index);
      const no = Number(record.message?.no);
      if (Number.isFinite(no)) this._recordsByNo.set(no, record);
    });
  }

  _rebuildRenderUnits() {
    const messages = this._records.map((record) => record.message);
    const suppliedKeys = this.getUnitKeys?.(messages);
    const unitKeys = Array.isArray(suppliedKeys) &&
        suppliedKeys.length === messages.length
      ? suppliedKeys
      : messages.map((_, index) => index);

    this._unitStartByIndex = new Array(messages.length);
    this._unitEndByIndex = new Array(messages.length);
    let start = 0;
    while (start < unitKeys.length) {
      let end = start + 1;
      while (end < unitKeys.length && unitKeys[end] === unitKeys[start]) end++;
      for (let index = start; index < end; index++) {
        this._unitStartByIndex[index] = start;
        this._unitEndByIndex[index] = end;
      }
      start = end;
    }
  }

  /**
   * Deterministic, bounded visible slice.
   *
   * Whole logical units are kept together only while the resulting span fits
   * `maxWindow`. A run larger than the bound (a >120-step turn is one unit) must
   * never expand the DOM without limit: the tail stays anchored to the newest
   * record, a fitting starting unit stays whole, and an oversized unit falls
   * back to the requested raw slice, capped. Paging therefore always progresses
   * instead of snapping back to the whole run.
   */
  _getVisibleBounds(start, end) {
    const length = this._records.length;
    if (!length) return { start: 0, end: 0 };
    const sliceStart = Math.max(0, Math.min(Number(start) || 0, length));
    const sliceEnd = Math.max(sliceStart, Math.min(Number(end) || 0, length));
    if (sliceEnd <= sliceStart) return { start: sliceStart, end: sliceEnd };

    const firstUnitStart = this._unitStartByIndex?.[sliceStart] ?? sliceStart;
    const lastUnitEnd = this._unitEndByIndex?.[sliceEnd - 1] ?? sliceEnd;
    const bound = firstUnitStart + this.maxWindow;
    if (lastUnitEnd - firstUnitStart <= this.maxWindow) {
      return { start: firstUnitStart, end: lastUnitEnd };
    }

    // Tail windows must include the newest record so follow-tail and "at tail"
    // detection keep working; bound backwards instead of forwards.
    if (sliceEnd >= length) {
      if (length - firstUnitStart <= this.maxWindow) {
        return { start: firstUnitStart, end: length };
      }
      return { start: Math.max(firstUnitStart, length - this.maxWindow), end: length };
    }

    const startUnitEnd = this._unitEndByIndex?.[sliceStart] ?? sliceStart;
    if (startUnitEnd - firstUnitStart <= this.maxWindow) {
      // The unit under the requested start fits: keep it whole and take the
      // newest fitting end (a partly visible newer unit may continue below).
      const targetEnd = Math.min(Math.max(sliceEnd, Math.min(startUnitEnd, bound)), bound);
      return { start: firstUnitStart, end: Math.max(sliceStart + 1, targetEnd) };
    }

    // Oversized starting unit: a bounded raw slice is the only deterministic
    // answer; the caller's page step still moves it in both directions.
    return {
      start: sliceStart,
      end: Math.min(sliceEnd, sliceStart + this.maxWindow),
    };
  }

  _clampBounds() {
    this.start = Math.max(0, Math.min(this.start, this._records.length));
    this.end = Math.max(this.start, Math.min(this.end, this._records.length));
  }
}

/**
 * Per-message DOM reuse cache.
 *
 * A state push hands the renderer the whole visible window (~60 items) even when
 * only one log entry changed. Re-running every message handler for all of them
 * cost ~248 `setMessage` calls and ~550 ms per streamed snapshot, so a message
 * whose *render inputs* are unchanged keeps its existing element.
 *
 * Kept as a separate module because the signature is the whole safety property:
 * any input a handler reads but the signature omits becomes stale DOM that never
 * errors. `tests/test_message_render_cache.mjs` pins that behaviour.
 */

const SIGNATURE_SEPARATOR = "\u241f";

/**
 * Everything a message handler renders from.
 * @param {any} message log item
 * @param {{ groupKey?: string, isStep?: boolean, showToolArgs?: boolean }} extra
 *   Render inputs that do not live on the message itself:
 *   - `groupKey`: the classifier runs over the whole window, so an unchanged
 *     message can be promoted from standalone into a substantive process unit
 *     when a later step arrives.
 *   - `isStep`: a type can be reclassified as a process step at runtime.
 *   - `showToolArgs`: `drawMessageAgent` adds tool name/args to the displayed
 *     kvps when this preference is on.
 */
export function messageRenderSignature(message, extra = {}) {
  if (!message || typeof message !== "object") return "";
  const content = message.content;
  return JSON.stringify([
    message.type || "",
    message.heading || "",
    typeof content === "string" ? content : content ?? null,
    message.kvps ?? null,
    message.timestamp || "",
    message.agentno ?? 0,
    extra.groupKey || "",
    extra.isStep ? 1 : 0,
    extra.showToolArgs ? 1 : 0,
  ]);
}

/** Bounded map wrapper: a miss just re-renders, so entries may be dropped. */
export function createRenderCache({ limit = 400 } = {}) {
  let entries = new Map();
  return {
    shouldReuse(key, signature) {
      return Boolean(key) && entries.get(key) === signature;
    },
    remember(key, signature) {
      if (!key) return;
      if (entries.size > limit) entries.clear();
      entries.set(key, signature);
    },
    forget(key) {
      entries.delete(key);
    },
    clear() {
      entries.clear();
    },
    get size() {
      return entries.size;
    },
  };
}

/**
 * Parse an A0 timestamp into milliseconds.
 *
 * Payload timestamps arrive in three shapes and a plain subtraction is only
 * correct for one of them:
 *  - ISO-8601 strings (`agent.py` `Context.output()` -> `serialize_datetime`).
 *    `"2026-11-08T12:00:00+00:00" - "2026-11-07T12:00:00+00:00"` is NaN, and a
 *    NaN comparator makes `Array.prototype.sort` a silent no-op.
 *  - unix seconds as a float string (log `timestamp`).
 *  - plain numbers.
 */
export function timeToMs(value) {
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return 0;
    // Heuristic: anything below ~year 33658 is seconds, above is already ms.
    return Math.abs(value) < 1e11 ? value * 1000 : value;
  }
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) return 0;
    const numeric = Number(trimmed);
    if (Number.isFinite(numeric)) return timeToMs(numeric);
    const parsed = Date.parse(trimmed);
    return Number.isFinite(parsed) ? parsed : 0;
  }
  return 0;
}

/** Newest first; stable for equal timestamps. */
export function compareNewestFirst(left, right) {
  return timeToMs(right?.created_at) - timeToMs(left?.created_at);
}

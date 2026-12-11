/**
 * Where you were reading, per session.
 *
 * Switching sessions always dropped you at the newest message, which is the
 * right answer exactly once — the first time you open one. Come back to a
 * session you were reading three hours up and you land at the bottom again,
 * with no way back except the jump rail.
 *
 * The anchor is a MESSAGE, not a pixel offset. Transcript height is not
 * stable: markdown and Shiki resolve asynchronously, long messages mount
 * folded, and paging older history in shifts everything down by however tall
 * it turns out to be. A scrollTop captured before any of that is wrong by the
 * time it is restored. A message's timestamp survives all three — and survives
 * a reconnect replay, which hands back equal-but-not-identical event objects
 * and so invalidates anything keyed on object identity.
 *
 * `ts === null` means "was at the bottom", which is different from having no
 * anchor at all: it says to stay pinned and keep following new messages.
 */
export interface ScrollAnchor {
  /** ISO timestamp of the message at the top of the viewport, or null = bottom. */
  ts: string | null;
  /** Pixels between the scroller's top edge and that message's top. */
  delta: number;
}

const anchors = new Map<string, ScrollAnchor>();

/** How many sessions keep a remembered position. Generous — an anchor is two
 *  numbers, not a transcript — but not unbounded on a PWA that never reloads. */
const MAX_REMEMBERED = 40;

export function rememberScroll(sessionId: string, anchor: ScrollAnchor): void {
  if (!sessionId) return;
  // Re-insert so the Map's insertion order is a recency order.
  anchors.delete(sessionId);
  anchors.set(sessionId, anchor);
  while (anchors.size > MAX_REMEMBERED) {
    const oldest = anchors.keys().next();
    if (oldest.done) break;
    anchors.delete(oldest.value);
  }
}

export function recallScroll(sessionId: string): ScrollAnchor | null {
  if (!sessionId) return null;
  return anchors.get(sessionId) ?? null;
}

/** Test seam — module state would otherwise leak between cases. */
export function forgetAllScroll(): void {
  anchors.clear();
}

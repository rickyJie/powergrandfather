/**
 * Where you were reading in a terminal, per session.
 *
 * Switching sessions drops you at the newest output, which is the right answer
 * exactly once — the first time you open one. Come back to a session you were
 * reading two hundred lines up and you land at the tail again, with nothing to
 * say where you had been. The mobile client grew a remembered position first
 * (`mobile/frontend/src/lib/scrollMemory.ts`); this is the same idea against a
 * terminal buffer instead of a message list, and the differences are all forced
 * by what a terminal is.
 *
 * **The anchor is a ROW'S TEXT, not a row number.** Nothing about a buffer
 * index survives a session switch. `attach()` disposes the Terminal and the
 * server replays its ring buffer into a fresh one, so:
 *
 *   - counting from the TOP is wrong, because the ring buffer evicts from the
 *     front and a replay can begin further in than the last one did;
 *   - counting from the BOTTOM is wrong the moment the session produced any
 *     output while you were away — the rows you were reading have been pushed
 *     up by however much arrived.
 *
 * So `fromBottom` is kept only as a hint for where to start looking, and the
 * row is found by matching its text near that estimate. Nearest match wins, so
 * a line that repeats (a prompt, a progress row) resolves to the copy closest
 * to where we think you were rather than the first one in the buffer.
 *
 * `fromBottom === 0` means "was at the bottom", which is not the same as having
 * no anchor: it says to stay pinned and keep following new output. It is also
 * what an alternate-screen buffer (codex, vim — no scrollback, `baseY` is
 * always 0) naturally produces, which is correct without a special case.
 */

export interface TerminalAnchor {
  /** Rows between the top of the viewport and the scrollback base. 0 = bottom. */
  fromBottom: number
  /** Right-trimmed text of the anchor row. Empty when the viewport was blank. */
  text: string
  /** How many rows below the viewport top the anchor row sat. */
  offset: number
}

/**
 * The slice of xterm's `IBuffer` this module needs.
 *
 * Structural on purpose: a real `Terminal` needs a canvas / WebGL context to
 * open, so anchoring math that took one could only ever be tested through the
 * DOM. `useTerminalManager` builds one of these from `term.buffer.active`.
 */
export interface BufferView {
  /** Buffer line index of the top of the bottom page (xterm `baseY`). */
  baseY: number
  /** Buffer line index at the top of the viewport (xterm `viewportY`). */
  viewportY: number
  /** Viewport height in rows (xterm `Terminal.rows`). */
  rows: number
  /** Right-trimmed text of a buffer line; '' for indices that don't exist. */
  lineText: (y: number) => string
}

/**
 * How far either side of the geometric estimate we look for the anchor row.
 *
 * Bounded because a terminal repeats itself: an unbounded scan of a 5000-row
 * scrollback would happily match a bare prompt line three thousand rows from
 * where you actually were. 500 covers a session that emitted a few screenfuls
 * while you were gone and stops well short of that.
 */
const SEARCH_RADIUS = 500

/** The viewport was following the tail — nothing to restore. */
const AT_BOTTOM: TerminalAnchor = { fromBottom: 0, text: '', offset: 0 }

export function captureAnchor(view: BufferView): TerminalAnchor {
  const fromBottom = Math.max(0, view.baseY - view.viewportY)
  if (fromBottom === 0) return AT_BOTTOM
  // The topmost row is often blank (a wrapped command, a gap between turns),
  // and a blank row matches every other blank row in the buffer. Walk down to
  // the first row that carries something and remember its offset instead.
  for (let offset = 0; offset < view.rows; offset++) {
    const text = view.lineText(view.viewportY + offset)
    if (text.trim()) return { fromBottom, text, offset }
  }
  return { fromBottom, text: '', offset: 0 }
}

/**
 * Buffer line the viewport should be scrolled to, or `null` to leave it alone.
 *
 * Returning `null` is a real answer, used whenever restoring would be worse
 * than not restoring — see the estimate check below.
 */
export function resolveAnchor(view: BufferView, anchor: TerminalAnchor): number | null {
  if (anchor.fromBottom <= 0) return null
  const estimate = view.baseY - anchor.fromBottom

  if (anchor.text) {
    const found = findNearestRow(view, anchor.text, estimate)
    if (found !== null) {
      return clamp(found - anchor.offset, 0, view.baseY)
    }
  }

  // No content match, so all we have left is the estimate — and it is only
  // worth acting on while it still lands inside the buffer. A replay that came
  // back shorter than the last one (ring-buffer eviction, a compacted TUI
  // frame) drives it negative, and clamping that to 0 would slam the viewport
  // to the very top of a session the user was reading twenty rows from the
  // bottom of. Staying at the tail is the honest failure.
  if (estimate < 0) return null
  return Math.min(estimate, view.baseY)
}

function findNearestRow(view: BufferView, text: string, estimate: number): number | null {
  const lo = 0
  const hi = Math.max(0, view.baseY + view.rows - 1)
  for (let d = 0; d <= SEARCH_RADIUS; d++) {
    const up = estimate - d
    if (up >= lo && up <= hi && view.lineText(up) === text) return up
    if (d === 0) continue
    const down = estimate + d
    if (down >= lo && down <= hi && view.lineText(down) === text) return down
  }
  return null
}

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value))
}

// ---------------------------------------------------------------------------
// The store itself — in memory, like the mobile one. A reload replays the ring
// buffer from scratch anyway, and an anchor pinned to output from yesterday is
// worth less than landing at the tail.
// ---------------------------------------------------------------------------

const anchors = new Map<string, TerminalAnchor>()

/** How many sessions keep a remembered position. An anchor is two numbers and
 *  a line of text, not a scrollback, but the map should still not grow for the
 *  life of a tab that never reloads. */
const MAX_REMEMBERED = 40

export function rememberTerminalScroll(sessionId: string, anchor: TerminalAnchor): void {
  if (!sessionId) return
  // Re-insert so the Map's insertion order is a recency order.
  anchors.delete(sessionId)
  anchors.set(sessionId, anchor)
  while (anchors.size > MAX_REMEMBERED) {
    const oldest = anchors.keys().next()
    if (oldest.done) break
    anchors.delete(oldest.value)
  }
}

export function recallTerminalScroll(sessionId: string): TerminalAnchor | null {
  if (!sessionId) return null
  return anchors.get(sessionId) ?? null
}

/** Test seam — module state would otherwise leak between cases. */
export function forgetAllTerminalScroll(): void {
  anchors.clear()
}

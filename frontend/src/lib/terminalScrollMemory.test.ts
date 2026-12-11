import { beforeEach, describe, expect, it } from 'vitest'
import {
  captureAnchor,
  forgetAllTerminalScroll,
  recallTerminalScroll,
  rememberTerminalScroll,
  resolveAnchor,
  type BufferView,
} from './terminalScrollMemory'

const ROWS = 10

/** A buffer shaped like xterm's: `baseY` is the top of the bottom page, so a
 *  buffer of N lines showing ROWS of them has `baseY = N - ROWS`. */
function view(lines: string[], viewportY?: number): BufferView {
  const baseY = Math.max(0, lines.length - ROWS)
  return {
    baseY,
    viewportY: viewportY ?? baseY,
    rows: ROWS,
    lineText: (y) => lines[y] ?? '',
  }
}

/** 120 distinct lines — distinct so a match is unambiguous about WHICH row. */
function numbered(count = 120, from = 0): string[] {
  return Array.from({ length: count }, (_, i) => `line ${from + i}`)
}

describe('captureAnchor', () => {
  it('reports the tail as fromBottom 0', () => {
    const anchor = captureAnchor(view(numbered()))
    expect(anchor.fromBottom).toBe(0)
  })

  it('measures from the bottom and names the row at the viewport top', () => {
    const anchor = captureAnchor(view(numbered(), 50))
    expect(anchor).toEqual({ fromBottom: 60, text: 'line 50', offset: 0 })
  })

  it('skips blank rows — a blank row matches every other blank row', () => {
    const lines = numbered()
    lines[50] = ''
    lines[51] = '   '
    const anchor = captureAnchor(view(lines, 50))
    expect(anchor).toEqual({ fromBottom: 60, text: 'line 52', offset: 2 })
  })

  it('accepts a wholly blank viewport rather than inventing an anchor', () => {
    const lines = numbered()
    for (let i = 50; i < 50 + ROWS; i++) lines[i] = ''
    const anchor = captureAnchor(view(lines, 50))
    expect(anchor).toEqual({ fromBottom: 60, text: '', offset: 0 })
  })

  it('treats an alternate-screen buffer as being at the tail', () => {
    // A full-screen TUI (codex, vim) has no scrollback at all: baseY is always
    // 0, so there is no position to remember and nothing to restore.
    const alt: BufferView = { baseY: 0, viewportY: 0, rows: ROWS, lineText: () => 'tui' }
    expect(captureAnchor(alt).fromBottom).toBe(0)
  })
})

describe('resolveAnchor', () => {
  it('round-trips an unchanged buffer to the row it came from', () => {
    const lines = numbered()
    const anchor = captureAnchor(view(lines, 50))
    expect(resolveAnchor(view(lines, 119), anchor)).toBe(50)
  })

  it('puts the anchor row back at the same offset from the viewport top', () => {
    const lines = numbered()
    lines[50] = ''
    const anchor = captureAnchor(view(lines, 50))
    expect(anchor.offset).toBe(1)
    // Output arrives, so the estimate (70) and the content answer (50) differ
    // and the offset subtraction is actually load-bearing. Restoring to 50,
    // not 51: the blank row belongs back at the top of the viewport.
    const after = [...lines, ...numbered(20, 120)]
    expect(view(after).baseY - anchor.fromBottom).toBe(70)
    expect(resolveAnchor(view(after), anchor)).toBe(50)
  })

  it('returns null for an anchor that was already at the tail', () => {
    expect(resolveAnchor(view(numbered()), { fromBottom: 0, text: '', offset: 0 })).toBeNull()
  })

  it('follows the content when output arrived while you were away', () => {
    const before = numbered()
    const anchor = captureAnchor(view(before, 50))
    // 20 more lines of output — counting from the bottom now points 20 rows
    // past what the user was reading.
    const after = [...before, ...numbered(20, 120)]
    expect(view(after).baseY - anchor.fromBottom).toBe(70) // the naive answer
    expect(resolveAnchor(view(after), anchor)).toBe(50) // the content's answer
  })

  it('follows the content when the replay began further in', () => {
    const before = numbered()
    const anchor = captureAnchor(view(before, 50))
    // The server's ring buffer evicted its first 30 lines, so every row the
    // replay does carry sits 30 lower than it did last time — AND 20 new lines
    // arrived at the tail. Eviction alone shifts baseY and the content by the
    // same amount and so cannot tell the two algorithms apart; the append is
    // what makes counting-from-the-bottom give a different (wrong) answer.
    const after = [...before.slice(30), ...numbered(20, 120)]
    expect(view(after).baseY - anchor.fromBottom).toBe(40) // the naive answer
    expect(resolveAnchor(view(after), anchor)).toBe(20) // the content's answer
  })

  it('resolves a repeated line to the copy nearest where you were', () => {
    const lines = numbered()
    lines[20] = '> '
    lines[60] = '> '
    lines[100] = '> '
    // fromBottom 45 against baseY 110 estimates row 65 — between two copies,
    // so the answer can only come from the search: 60 is five rows away, 100
    // is thirty-five.
    const anchor = { fromBottom: 45, text: '> ', offset: 0 }
    expect(resolveAnchor(view(lines), anchor)).toBe(60)
  })

  it('falls back to the estimate when the anchor row moved out of reach', () => {
    // The search window is bounded (500 rows) precisely so a terminal's
    // repetition cannot match something far away; a row that really did move
    // that far is no longer findable and the estimate is all that is left.
    const lines = numbered(2000)
    const anchor = { fromBottom: 100, text: 'line 5', offset: 0 }
    expect(resolveAnchor(view(lines), anchor)).toBe(1890)
  })

  it('stays at the tail rather than jumping to the top of a shorter replay', () => {
    // 20 rows up from the bottom of a long session; the session comes back as
    // 15 rows total. Clamping the estimate would land on row 0 — the very top
    // of a buffer the user was reading the end of.
    const anchor = { fromBottom: 20, text: 'gone', offset: 0 }
    expect(resolveAnchor(view(numbered(15)), anchor)).toBeNull()
  })

  it('never scrolls past the tail', () => {
    const lines = numbered()
    const anchor = { fromBottom: 1, text: 'line 119', offset: 0 }
    const resolved = resolveAnchor(view(lines), anchor)
    expect(resolved).toBeLessThanOrEqual(view(lines).baseY)
  })

  it('declines to restore into an alternate-screen buffer', () => {
    const alt: BufferView = { baseY: 0, viewportY: 0, rows: ROWS, lineText: () => 'tui' }
    expect(resolveAnchor(alt, { fromBottom: 40, text: 'line 50', offset: 0 })).toBeNull()
  })
})

describe('the store', () => {
  beforeEach(forgetAllTerminalScroll)

  it('round-trips an anchor by session id', () => {
    const anchor = { fromBottom: 12, text: 'x', offset: 0 }
    rememberTerminalScroll('sid-a', anchor)
    expect(recallTerminalScroll('sid-a')).toEqual(anchor)
    expect(recallTerminalScroll('sid-b')).toBeNull()
  })

  it('ignores an empty session id on both sides', () => {
    rememberTerminalScroll('', { fromBottom: 1, text: 'x', offset: 0 })
    expect(recallTerminalScroll('')).toBeNull()
  })

  it('evicts by recency, not by insertion', () => {
    for (let i = 0; i < 40; i++) {
      rememberTerminalScroll(`sid-${i}`, { fromBottom: i + 1, text: 'x', offset: 0 })
    }
    // Touch the oldest, then overflow by one.
    rememberTerminalScroll('sid-0', { fromBottom: 99, text: 'x', offset: 0 })
    rememberTerminalScroll('sid-new', { fromBottom: 1, text: 'x', offset: 0 })

    expect(recallTerminalScroll('sid-0')?.fromBottom).toBe(99)
    expect(recallTerminalScroll('sid-1')).toBeNull()
    expect(recallTerminalScroll('sid-new')).not.toBeNull()
  })
})

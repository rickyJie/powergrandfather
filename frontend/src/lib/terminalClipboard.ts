export interface TerminalSelection {
  hasSelection(): boolean
  getSelection(): string
  clearSelection(): void
}

export type TerminalCopyResult = 'none' | 'copied' | 'failed'

/** Mirror a TUI drag into xterm's selection so the normal right-click copy works. */
export function selectTerminalDrag(
  terminal: { cols: number; rows: number; buffer: { active: { viewportY: number } }; select(column: number, row: number, length: number): void },
  rect: Pick<DOMRect, 'left' | 'top' | 'width' | 'height'>,
  start: { x: number; y: number },
  end: { x: number; y: number },
): void {
  if (rect.width <= 0 || rect.height <= 0) return
  const cell = (point: { x: number; y: number }) => {
    const col = Math.max(0, Math.min(terminal.cols - 1, Math.floor((point.x - rect.left) / rect.width * terminal.cols)))
    const row = Math.max(0, Math.min(terminal.rows - 1, Math.floor((point.y - rect.top) / rect.height * terminal.rows)))
    return (row + terminal.buffer.active.viewportY) * terminal.cols + col
  }
  const a = cell(start)
  const b = cell(end)
  const first = Math.min(a, b)
  terminal.select(first % terminal.cols, Math.floor(first / terminal.cols), Math.abs(b - a) + 1)
}

export interface ClipboardWriter {
  clipboard?: {
    writeText(text: string): Promise<void>
  }
}

export interface TerminalClipboardGesture {
  /** Snapshot the selection before xterm handles the right mouse button. */
  capture(terminal: TerminalSelection): boolean
  /** Let the caller route paste without awaiting an async copy attempt. */
  hasSelection(terminal: TerminalSelection): boolean
  /** Copy the snapshot, falling back to the selection still present now. */
  copy(
    terminal: TerminalSelection,
    nav?: ClipboardWriter,
    doc?: Document,
  ): Promise<TerminalCopyResult>
  /** Text copied by this terminal while the page has stayed focused. */
  ownCopiedText(): string | null
  recordOwnCopy(text: string): void
  invalidateOwnCopy(): void
  reset(): void
}

function legacyCopy(text: string, doc: Document): boolean {
  const active = doc.activeElement
  const textarea = doc.createElement('textarea')
  textarea.value = text
  textarea.readOnly = true
  textarea.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0'
  doc.body.appendChild(textarea)
  textarea.focus()
  textarea.select()
  textarea.setSelectionRange(0, text.length)
  try {
    return doc.execCommand?.('copy') ?? false
  } catch {
    return false
  } finally {
    textarea.remove()
    if (active instanceof HTMLElement) {
      try { active.focus({ preventScroll: true }) } catch { active.focus() }
    }
  }
}

async function copyText(
  text: string,
  terminal: TerminalSelection,
  nav: ClipboardWriter,
  doc: Document,
): Promise<TerminalCopyResult> {
  if (!text) return 'failed'

  if (nav.clipboard?.writeText) {
    try {
      // Chrome/Edge report completion only after the system clipboard write.
      // execCommand('copy') returning true is not sufficient evidence for the
      // success toast or the in-page paste cache.
      await nav.clipboard.writeText(text)
      terminal.clearSelection()
      return 'copied'
    } catch {
      return 'failed'
    }
  }

  // Older browsers without the Async Clipboard API retain the DOM copy path.
  if (legacyCopy(text, doc)) {
    terminal.clearSelection()
    return 'copied'
  }
  return 'failed'
}

/** Copy the current xterm selection from a context-menu gesture. */
export async function copyTerminalSelection(
  terminal: TerminalSelection,
  nav: ClipboardWriter = navigator,
  doc: Document = document,
): Promise<TerminalCopyResult> {
  if (!terminal.hasSelection()) return 'none'
  return copyText(terminal.getSelection(), terminal, nav, doc)
}

/**
 * Preserve the selection across xterm's own right-button handling.
 *
 * xterm may clear its selection between `mousedown` and `contextmenu`. The
 * caller captures in the mousedown capture phase, then consumes exactly once
 * from the context-menu handler.
 */
export function createTerminalClipboardGesture(): TerminalClipboardGesture {
  let capturedSelection: string | null = null
  let ownCopy: { text: string; expiresAt: number } | null = null

  return {
    capture(terminal) {
      capturedSelection = terminal.hasSelection() ? terminal.getSelection() : null
      return Boolean(capturedSelection)
    },
    hasSelection(terminal) {
      return Boolean(capturedSelection) || terminal.hasSelection()
    },
    async copy(terminal, nav = navigator, doc = document) {
      const text = capturedSelection
      capturedSelection = null
      const selected = text || (terminal.hasSelection() ? terminal.getSelection() : '')
      if (!selected) return 'none'
      ownCopy = null
      const result = await copyText(selected, terminal, nav, doc)
      if (result === 'copied') ownCopy = { text: selected, expiresAt: Date.now() + 60_000 }
      return result
    },
    ownCopiedText() {
      if (ownCopy && ownCopy.expiresAt > Date.now()) return ownCopy.text
      ownCopy = null
      return null
    },
    recordOwnCopy(text) {
      ownCopy = text ? { text, expiresAt: Date.now() + 60_000 } : null
    },
    invalidateOwnCopy() {
      ownCopy = null
    },
    reset() {
      capturedSelection = null
    },
  }
}

/** Track a TUI's mouse selection when xterm delegates mouse input to it. */
export function createTerminalMouseSelection() {
  let origin: { x: number; y: number } | null = null
  let dragged = false
  let selected = false
  return {
    down(x: number, y: number) {
      origin = { x, y }
      dragged = false
    },
    move(x: number, y: number, leftPressed: boolean) {
      if (!origin || !leftPressed) return
      if (Math.hypot(x - origin.x, y - origin.y) >= 5) {
        dragged = true
        selected = true
      }
    },
    up() {
      if (origin && !dragged) selected = false
      origin = null
    },
    hasSelection() { return selected },
    reset() { origin = null; dragged = false; selected = false },
  }
}

/** xterm selection wins; otherwise let a mouse-aware TUI own its selection. */
export function routeTerminalContextMenu(
  event: MouseEvent,
  gesture: TerminalClipboardGesture,
  terminal: TerminalSelection,
  tuiHasSelection = false,
): 'copy' | 'terminal-copy' | 'paste' {
  event.preventDefault()
  if (gesture.hasSelection(terminal)) return 'copy'
  return tuiHasSelection ? 'terminal-copy' : 'paste'
}

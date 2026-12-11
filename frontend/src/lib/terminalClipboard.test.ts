import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  copyTerminalSelection,
  createTerminalClipboardGesture,
  createTerminalMouseSelection,
  routeTerminalContextMenu,
  selectTerminalDrag,
  type TerminalSelection,
} from './terminalClipboard'

function selected(text = 'selected output') {
  const terminal: TerminalSelection = {
    hasSelection: () => true,
    getSelection: () => text,
    clearSelection: vi.fn(),
  }
  return terminal
}

describe('terminal selection copy', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: undefined,
    })
  })

  it('falls back to execCommand when the async Clipboard API is unavailable', async () => {
    const terminal = selected()
    const execCommand = vi.fn(() => true)
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommand,
    })

    const result = await copyTerminalSelection(
      terminal,
      { clipboard: undefined },
    )

    expect(result).toBe('copied')
    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(terminal.clearSelection).toHaveBeenCalledOnce()
  })

  it('uses the async Clipboard API as the source of copy success', async () => {
    const terminal = selected('codex output')
    const writeText = vi.fn().mockResolvedValue(undefined)
    const execCommand = vi.fn(() => false)
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommand,
    })

    const result = await copyTerminalSelection(
      terminal,
      { clipboard: { writeText } },
    )

    expect(result).toBe('copied')
    expect(writeText).toHaveBeenCalledWith('codex output')
    expect(execCommand).not.toHaveBeenCalled()
    expect(terminal.clearSelection).toHaveBeenCalledOnce()
  })

  it('does not report success from execCommand when the Clipboard API rejects', async () => {
    const terminal = selected()
    const writeText = vi.fn().mockRejectedValue(new DOMException('blocked'))
    const execCommand = vi.fn(() => true)
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommand,
    })

    const result = await copyTerminalSelection(
      terminal,
      { clipboard: { writeText } },
    )

    expect(result).toBe('failed')
    expect(execCommand).not.toHaveBeenCalled()
    expect(terminal.clearSelection).not.toHaveBeenCalled()
  })

  it('writes the selected text through the Clipboard API during the right-click gesture', async () => {
    const terminal = selected('text from the terminal')
    const execCommand = vi.fn(() => true)
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommand,
    })
    const writeText = vi.fn().mockResolvedValue(undefined)

    const result = await copyTerminalSelection(terminal, { clipboard: { writeText } })

    expect(result).toBe('copied')
    expect(execCommand).not.toHaveBeenCalled()
    expect(writeText).toHaveBeenCalledWith('text from the terminal')
    expect(terminal.clearSelection).toHaveBeenCalledOnce()
  })

  it('keeps the selection when every copy mechanism fails', async () => {
    const terminal = selected()
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: vi.fn(() => false),
    })

    const result = await copyTerminalSelection(
      terminal,
      { clipboard: undefined },
    )

    expect(result).toBe('failed')
    expect(terminal.clearSelection).not.toHaveBeenCalled()
  })

  it('copies the selection captured before xterm clears it on right-click', async () => {
    let hasSelection = true
    const terminal: TerminalSelection = {
      hasSelection: () => hasSelection,
      getSelection: () => 'captured before mousedown',
      clearSelection: vi.fn(),
    }
    const writeText = vi.fn().mockResolvedValue(undefined)
    const gesture = createTerminalClipboardGesture()

    gesture.capture(terminal)
    hasSelection = false
    const result = await gesture.copy(terminal, { clipboard: { writeText } })

    expect(result).toBe('copied')
    expect(writeText).toHaveBeenCalledWith('captured before mousedown')
    expect(terminal.clearSelection).toHaveBeenCalledOnce()

    const nextResult = await gesture.copy(terminal, { clipboard: { writeText } })
    expect(nextResult).toBe('none')
    expect(writeText).toHaveBeenCalledOnce()
  })

  it('pastes a recent in-page copy without a second clipboard read', async () => {
    const terminal = selected('copied from Codex')
    const gesture = createTerminalClipboardGesture()
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: vi.fn(() => true),
    })

    gesture.capture(terminal)
    expect(await gesture.copy(terminal, { clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } })).toBe('copied')
    expect(gesture.ownCopiedText()).toBe('copied from Codex')

    const nextClick = new MouseEvent('contextmenu', { cancelable: true })
    const noSelection: TerminalSelection = {
      hasSelection: () => false,
      getSelection: () => '',
      clearSelection: vi.fn(),
    }
    expect(routeTerminalContextMenu(nextClick, gesture, noSelection)).toBe('paste')
    expect(gesture.ownCopiedText()).toBe('copied from Codex')
    gesture.invalidateOwnCopy()
    expect(gesture.ownCopiedText()).toBeNull()
  })

  it('does not reuse a previous copy after a later copy fails', async () => {
    const gesture = createTerminalClipboardGesture()
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: vi.fn(() => true),
    })
    expect(await gesture.copy(selected('first'), { clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } })).toBe('copied')

    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: vi.fn(() => false),
    })
    expect(await gesture.copy(selected('second'), { clipboard: undefined })).toBe('failed')
    expect(gesture.ownCopiedText()).toBeNull()
  })

  it('decides whether a right-click has a selection synchronously', () => {
    const terminal: TerminalSelection = {
      hasSelection: () => false,
      getSelection: () => '',
      clearSelection: vi.fn(),
    }
    const gesture = createTerminalClipboardGesture()

    expect(gesture.capture(terminal)).toBe(false)
    expect(gesture.hasSelection(terminal)).toBe(false)

    const selectedTerminal = selected('copy me')
    expect(gesture.capture(selectedTerminal)).toBe(true)
    expect(gesture.hasSelection(terminal)).toBe(true)
  })

  it('routes an unselected right-click to immediate paste', () => {
    const terminal: TerminalSelection = {
      hasSelection: () => false,
      getSelection: () => '',
      clearSelection: vi.fn(),
    }
    const gesture = createTerminalClipboardGesture()
    gesture.capture(terminal)
    const event = new MouseEvent('contextmenu', { cancelable: true })

    expect(routeTerminalContextMenu(event, gesture, terminal)).toBe('paste')
    expect(event.defaultPrevented).toBe(true)
  })

  it('suppresses the native menu when selected text should be copied', () => {
    const terminal = selected()
    const gesture = createTerminalClipboardGesture()
    gesture.capture(terminal)
    const event = new MouseEvent('contextmenu', { cancelable: true })

    expect(routeTerminalContextMenu(event, gesture, terminal)).toBe('copy')
    expect(event.defaultPrevented).toBe(true)
  })
})

describe('mouse-aware terminal selection', () => {
  it('converts a TUI drag into an xterm selection for right-click copy', () => {
    const select = vi.fn()
    const terminal = { cols: 80, rows: 24, buffer: { active: { viewportY: 10 } }, select }
    const rect = { left: 0, top: 0, width: 800, height: 480 }
    selectTerminalDrag(terminal, rect, { x: 21, y: 21 }, { x: 51, y: 21 })
    expect(select).toHaveBeenCalledWith(2, 11, 4)
    selectTerminalDrag(terminal, rect, { x: 51, y: 41 }, { x: 21, y: 21 })
    expect(select).toHaveBeenLastCalledWith(2, 11, 84)
  })
  it('keeps a drag selected until a plain left click clears it', () => {
    const selection = createTerminalMouseSelection()
    selection.down(10, 10)
    selection.move(50, 10, true)
    selection.up()
    expect(selection.hasSelection()).toBe(true)

    const terminal: TerminalSelection = {
      hasSelection: () => false,
      getSelection: () => '',
      clearSelection: vi.fn(),
    }
    const event = new MouseEvent('contextmenu', { cancelable: true })
    expect(routeTerminalContextMenu(event, createTerminalClipboardGesture(), terminal, selection.hasSelection())).toBe('terminal-copy')
    expect(event.defaultPrevented).toBe(true)

    selection.down(15, 15)
    selection.up()
    expect(selection.hasSelection()).toBe(false)
    const next = new MouseEvent('contextmenu', { cancelable: true })
    expect(routeTerminalContextMenu(next, createTerminalClipboardGesture(), terminal, selection.hasSelection())).toBe('paste')
  })

  it('does not treat pointer motion without the left button as a selection', () => {
    const selection = createTerminalMouseSelection()
    selection.down(10, 10)
    selection.move(50, 10, false)
    selection.up()
    expect(selection.hasSelection()).toBe(false)
  })
})

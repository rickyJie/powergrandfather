import { afterEach, expect, it, vi } from 'vitest'

const { paste, sockets, oscHandlers, writes } = vi.hoisted(() => {
  const oscHandlers: ((data: string) => boolean)[] = []
  return {
    paste: vi.fn(),
    sockets: [] as any[],
    oscHandlers,
    writes: vi.fn((data: string | Uint8Array, done?: () => void) => {
      const output = typeof data === 'string' ? data : new TextDecoder().decode(data)
      for (const match of output.matchAll(/\x1b\]52;([^\x07]*)\x07/g)) {
        oscHandlers.at(-1)?.(match[1])
      }
      done?.()
    }),
  }
})
vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    cols = 80
    rows = 24
    paste = paste
    buffer = { active: { baseY: 0, viewportY: 0, length: 0 } }
    parser = { registerOscHandler: vi.fn((_id: number, handler: (data: string) => boolean) => {
      oscHandlers.push(handler)
      return { dispose() {} }
    }) }
    loadAddon() {}
    open() {}
    attachCustomKeyEventHandler() {}
    onData() {}
    dispose() {}
    refresh() {}
    resize() {}
    focus() {}
    write = writes
  },
}))
vi.mock('@xterm/addon-fit', () => ({ FitAddon: class { proposeDimensions() { return { cols: 80, rows: 24 } } } }))
vi.mock('@xterm/addon-webgl', () => ({ WebglAddon: class { onContextLoss() {} } }))
vi.mock('@xterm/addon-canvas', () => ({ CanvasAddon: class {} }))
vi.mock('./useXtermFileLinks', () => ({ attachXtermFileLinks: () => ({ dispose() {} }) }))

import { useTerminalManager } from './useTerminalManager'

afterEach(() => {
  vi.unstubAllGlobals()
  sockets.length = 0
  oscHandlers.length = 0
  paste.mockClear()
  writes.mockClear()
})

it('sends control buttons as raw bytes even with a paste-capable terminal', async () => {
  vi.stubGlobal('requestAnimationFrame', (fn: FrameRequestCallback) => { fn(0); return 0 })
  vi.stubGlobal('WebSocket', class {
    static OPEN = 1
    readyState = 1
    send = vi.fn()
    close() {}
    constructor() { sockets.push(this) }
  })
  const manager = useTerminalManager({ debug: false })
  const el = document.createElement('div')
  document.body.append(el)
  try {
    expect(manager.sendRaw('\x03')).toBe(false)
    await manager.attach(el, 'ws://test/terminal')
    for (const key of ['\x03', '\r', '\x1b[A', '\t', '\x1b']) {
      expect(manager.sendRaw(key)).toBe(true)
    }
    const bytes = sockets[0].send.mock.calls.filter((args: any[]) => typeof args[0] !== 'string')
    expect(bytes.map((args: any[]) => Array.from(args[0]))).toEqual([
      [3], [13], [27, 91, 65], [9], [27],
    ])
    expect(paste).not.toHaveBeenCalled()
    sockets[0].readyState = 3
    expect(manager.sendRaw('\r')).toBe(false)
  } finally {
    manager.detach()
    el.remove()
  }
})

it('does not repeat an OSC 52 clipboard write from terminal history on attach', async () => {
  vi.stubGlobal('requestAnimationFrame', (fn: FrameRequestCallback) => { fn(0); return 0 })
  vi.stubGlobal('isSecureContext', true)
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  vi.stubGlobal('WebSocket', class {
    static OPEN = 1
    readyState = 1
    send = vi.fn()
    close() {}
    constructor() { sockets.push(this) }
  })
  const onOsc52Copy = vi.fn()
  const manager = useTerminalManager({ debug: false, onOsc52Copy })
  const el = document.createElement('div')
  document.body.append(el)
  const encoded = new TextEncoder().encode('\x1b]52;c;Y29waWVk\x07')
  const osc52 = new ArrayBuffer(encoded.length)
  new Uint8Array(osc52).set(encoded)
  try {
    await manager.attach(el, 'ws://test/terminal')
    expect(oscHandlers).toHaveLength(1)
    expect(window.isSecureContext).toBe(true)
    sockets[0].onmessage({ data: osc52 }) // first binary frame is replay
    expect(writes).toHaveBeenCalled()
    expect(writeText).not.toHaveBeenCalled()
    expect(onOsc52Copy).not.toHaveBeenCalled()

    sockets[0].onmessage({ data: osc52 }) // later frames are live output
    expect(writeText).toHaveBeenCalledOnce()
    expect(writeText).toHaveBeenCalledWith('copied')
    expect(onOsc52Copy).toHaveBeenCalledOnce()

    manager.detach()
    await manager.attach(el, 'ws://test/terminal')
    sockets[1].onmessage({ data: osc52 }) // switching back replays the same history
    expect(writeText).toHaveBeenCalledOnce()

    manager.detach()
    await manager.attach(el, 'ws://test/terminal')
    sockets[2].onmessage({ data: new ArrayBuffer(0) }) // empty replay marker
    sockets[2].onmessage({ data: osc52 })
    expect(writeText).toHaveBeenCalledTimes(2)
  } finally {
    manager.detach()
    el.remove()
  }
})

it('requests OpenCode redraw only after replay parsing, including reconnects', async () => {
  vi.stubGlobal('requestAnimationFrame', (fn: FrameRequestCallback) => { fn(0); return 0 })
  vi.stubGlobal('WebSocket', class {
    static OPEN = 1
    readyState = 1
    send = vi.fn()
    close() {}
    constructor() { sockets.push(this) }
  })
  const manager = useTerminalManager({ debug: false })
  const el = document.createElement('div')
  document.body.append(el)
  let parsed: (() => void) | undefined
  try {
    await manager.attach(el, 'ws://test/terminal', 'opencode', { redrawAfterReplay: true })
    const socket = sockets[0]
    socket.send.mockClear()
    writes.mockImplementationOnce((_data, done) => { parsed = done })
    socket.onmessage({ data: new ArrayBuffer(0) })
    expect(socket.send).not.toHaveBeenCalled()
    parsed?.()
    expect(socket.send).toHaveBeenCalledExactlyOnceWith(JSON.stringify({ type: 'redraw', cols: 80, rows: 24 }))
    socket.onmessage({ data: new ArrayBuffer(0) })
    expect(socket.send).toHaveBeenCalledTimes(1)

    manager.reconnect()
    sockets[1].onmessage({ data: new ArrayBuffer(0) })
    expect(sockets[1].send).toHaveBeenCalledExactlyOnceWith(JSON.stringify({ type: 'redraw', cols: 80, rows: 24 }))

    // A delayed parser callback from an old session must not resize a new one.
    writes.mockImplementationOnce((_data, done) => { parsed = done })
    manager.reconnect()
    sockets[2].onmessage({ data: new ArrayBuffer(0) })
    await manager.attach(el, 'ws://test/other', 'shell')
    sockets[3].send.mockClear()
    parsed?.()
    expect(sockets[2].send).not.toHaveBeenCalled()
    sockets[3].onmessage({ data: new ArrayBuffer(0) })
    expect(sockets[3].send).not.toHaveBeenCalled()
  } finally {
    manager.detach()
    el.remove()
  }
})

import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  __resetTransportGate,
  configureProbe,
  installVisibilityWatch,
  noteTransportOk,
  noteTransportSuspect,
  RESUME_STALE_MS,
  waitForTransport,
} from './transportGate'

/** jsdom exposes `document.hidden` as a getter; drive it directly. */
function setHidden(value: boolean): void {
  Object.defineProperty(document, 'hidden', { value, configurable: true })
  document.dispatchEvent(new Event('visibilitychange'))
}

beforeEach(() => {
  __resetTransportGate()
  configureProbe(() => Promise.resolve())
})

describe('the healthy path costs nothing', () => {
  it('does not probe while the transport is known good', async () => {
    const probe = vi.fn().mockResolvedValue(undefined)
    configureProbe(probe)
    noteTransportOk()

    await waitForTransport('/api/sessions')

    expect(probe).not.toHaveBeenCalled()
  })

  it('never holds the probe behind itself', async () => {
    const probe = vi.fn().mockResolvedValue(undefined)
    configureProbe(probe)
    noteTransportSuspect()

    // If /api/health were gated like everything else, the first probe would
    // wait for a probe, and the gate would deadlock on the one request that
    // can open it.
    await waitForTransport('/api/health')

    expect(probe).not.toHaveBeenCalled()
  })
})

describe('a burst becomes one probe', () => {
  it('holds the whole fleet behind a single in-flight probe', async () => {
    let release: (() => void) | null = null
    const probe = vi.fn(
      () => new Promise<void>((resolve) => { release = resolve }),
    )
    configureProbe(probe)
    noteTransportSuspect()

    // Seven pollers resuming at once — this is the measured shape: 20 to 60
    // requests inside 16-57s, every one of them refused, none reaching the
    // server.
    const fleet = Array.from({ length: 7 }, (_, i) =>
      waitForTransport(`/api/poller-${i}`),
    )
    expect(probe).toHaveBeenCalledTimes(1)

    release!()
    await Promise.all(fleet)

    expect(probe).toHaveBeenCalledTimes(1)
  })

  it('lets the fleet through once the probe answers', async () => {
    configureProbe(() => Promise.resolve())
    noteTransportSuspect()

    await waitForTransport('/api/sessions')

    // Proven good — the next caller must not pay for another probe.
    const probe = vi.fn().mockResolvedValue(undefined)
    configureProbe(probe)
    await waitForTransport('/api/sessions')
    expect(probe).not.toHaveBeenCalled()
  })

  it('retries a failing probe instead of releasing the fleet into a dead path', async () => {
    const probe = vi
      .fn()
      .mockRejectedValueOnce(new Error('refused'))
      .mockRejectedValueOnce(new Error('refused'))
      .mockResolvedValueOnce(undefined)
    configureProbe(probe)
    noteTransportSuspect()

    await waitForTransport('/api/sessions')

    expect(probe).toHaveBeenCalledTimes(3)
  })
})

describe('what counts as evidence', () => {
  it('treats a 4xx/5xx as proof the path works', async () => {
    // A status code is an ANSWER. Only a missing response says anything about
    // the transport, and conflating the two would make every validation error
    // look like a broken tunnel.
    const probe = vi.fn().mockResolvedValue(undefined)
    configureProbe(probe)
    noteTransportSuspect()
    noteTransportOk()

    await waitForTransport('/api/sessions')

    expect(probe).not.toHaveBeenCalled()
  })
})

describe('resumption is the trigger', () => {
  it('marks the transport suspect after a long absence', async () => {
    const stop = installVisibilityWatch()
    const probe = vi.fn().mockResolvedValue(undefined)
    configureProbe(probe)
    noteTransportOk()

    setHidden(true)
    vi.setSystemTime(new Date(Date.now() + RESUME_STALE_MS + 1000))
    setHidden(false)

    await waitForTransport('/api/sessions')

    expect(probe).toHaveBeenCalledTimes(1)
    stop()
    vi.useRealTimers()
  })

  it('ignores a glance away', async () => {
    const stop = installVisibilityWatch()
    const probe = vi.fn().mockResolvedValue(undefined)
    configureProbe(probe)
    noteTransportOk()

    setHidden(true)
    setHidden(false)

    await waitForTransport('/api/sessions')

    // Below the threshold the pool is almost certainly still good; probing
    // every tab switch would add a request per glance and prove nothing.
    expect(probe).not.toHaveBeenCalled()
    stop()
  })
})

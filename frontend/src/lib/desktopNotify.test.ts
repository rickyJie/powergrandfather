// A NEW_MESSAGE row is born bodyless (the Stop hook reports the turn first and
// carries no assistant text) and gets its body 3-5s later from the JSONL tail.
// Firing on both pushes and relying on same-tag replacement to merge them
// produced TWO popups in practice, the first blank. So the blank one is held
// instead, and the count of popups per row is what these tests pin down.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { NotificationRow } from '../api/notifications'
import {
  cancelDesktopNotify,
  maybeDesktopNotify,
  queueDesktopNotify,
  setDesktopNotifEnabled,
} from './desktopNotify'

function row(overrides: Partial<NotificationRow> = {}): NotificationRow {
  return {
    id: 'n1',
    type: 'new_message',
    session_id: 's1',
    title: '1 new message',
    body: null,
    created_at: '2026-09-07T00:00:00Z',
    read_at: null,
    dismissed_at: null,
    metadata: { session_title: 'Review checkout' },
    ...overrides,
  }
}

let showNotification: ReturnType<typeof vi.fn>

beforeEach(() => {
  showNotification = vi.fn().mockResolvedValue(undefined)
  // jsdom serves this off Window.prototype as a getter, so assigning it (what
  // vi.stubGlobal does) silently leaves it false and every call short-circuits.
  Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true })
  // Only `permission` is read; requestPermission is never called on this path.
  vi.stubGlobal('Notification', { permission: 'granted' })
  Object.defineProperty(navigator, 'serviceWorker', {
    configurable: true,
    value: { ready: Promise.resolve({ showNotification }) },
  })
  // jsdom ships no matchMedia, and `isStandaloneDisplay()` calls it while
  // building the notification's data payload — so without this the whole body
  // throws into the function's own catch and skips silently.
  vi.stubGlobal('matchMedia', vi.fn().mockReturnValue({ matches: false }))
  // Unfocused: the in-app panel owns the focused case, so a focused app never
  // pops an OS notification at all.
  vi.spyOn(document, 'hasFocus').mockReturnValue(false)
  setDesktopNotifEnabled(true)
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  localStorage.clear()
})

describe('maybeDesktopNotify', () => {
  it('alerts by default', async () => {
    await maybeDesktopNotify(row({ body: 'Done — 3 tests pass' }))
    const [title, opts] = showNotification.mock.calls[0]
    expect(title).toBe('1 new message')
    expect(opts.renotify).toBe(true)
  })

  it('repaints in place without alerting again when told not to', async () => {
    await maybeDesktopNotify(row({ body: 'Done — 3 tests pass' }), { renotify: false })
    const [, opts] = showNotification.mock.calls[0]
    expect(opts.renotify).toBe(false)
    // Same tag as the alerting call, or it would stack a second popup instead
    // of replacing the bodyless one.
    expect(opts.tag).toBe('csm-sess-s1')
  })

  it('shows the session title alongside the body once it lands', async () => {
    await maybeDesktopNotify(row({ body: 'Done — 3 tests pass' }))
    expect(showNotification.mock.calls[0][1].body).toBe('Review checkout — Done — 3 tests pass')
  })

  it('shows the session title alone while the body is still missing', async () => {
    await maybeDesktopNotify(row({ body: null }))
    expect(showNotification.mock.calls[0][1].body).toBe('Review checkout')
  })

  it('stays silent while the app has focus', async () => {
    vi.spyOn(document, 'hasFocus').mockReturnValue(true)
    await maybeDesktopNotify(row({ body: 'Done' }))
    expect(showNotification).not.toHaveBeenCalled()
  })
})

describe('queueDesktopNotify', () => {
  // The hold is a real timer; drive it rather than waiting 6s per test.
  beforeEach(() => { vi.useFakeTimers({ shouldAdvanceTime: true }) })
  afterEach(() => { vi.useRealTimers() })

  // Each test needs its own row id — the hold map is module state that
  // survives between tests, and a leaked entry would silently absorb the
  // next test's first push.
  const fresh = (id: string, over: Partial<NotificationRow> = {}) => row({ id, ...over })

  async function settle() { await vi.advanceTimersByTimeAsync(0) }

  it('fires once, with the preview, when the body arrives inside the window', async () => {
    const blank = fresh('a')
    queueDesktopNotify(blank)
    await settle()
    expect(showNotification, 'blank popup should be held, not shown').not.toHaveBeenCalled()

    queueDesktopNotify(fresh('a', { body: 'Done — 3 tests pass' }), { isBodyUpdate: true })
    await settle()
    expect(showNotification).toHaveBeenCalledTimes(1)
    expect(showNotification.mock.calls[0][1].body).toContain('Done — 3 tests pass')

    // And the expired hold must not fire a second one later.
    await vi.advanceTimersByTimeAsync(10_000)
    expect(showNotification).toHaveBeenCalledTimes(1)
  })

  it('still fires blank if the words never come', async () => {
    queueDesktopNotify(fresh('b'))
    await vi.advanceTimersByTimeAsync(6000)
    expect(showNotification).toHaveBeenCalledTimes(1)
    expect(showNotification.mock.calls[0][1].body).toBe('Review checkout')
  })

  it('repaints without alerting when the body lands after the hold expired', async () => {
    queueDesktopNotify(fresh('c'))
    await vi.advanceTimersByTimeAsync(6000)
    expect(showNotification.mock.calls[0][1].renotify).toBe(true)

    queueDesktopNotify(fresh('c', { body: 'late' }), { isBodyUpdate: true })
    await settle()
    expect(showNotification).toHaveBeenCalledTimes(2)
    expect(showNotification.mock.calls[1][1].renotify, 'a correction must not buzz').toBe(false)
    // Same tag, so a platform that honours replacement shows one popup.
    expect(showNotification.mock.calls[1][1].tag).toBe(showNotification.mock.calls[0][1].tag)
  })

  it('does not hold a row that already has its body', async () => {
    queueDesktopNotify(fresh('d', { body: 'immediate' }))
    await settle()
    expect(showNotification).toHaveBeenCalledTimes(1)
  })

  it('drops a held popup when the row is read before it fires', async () => {
    queueDesktopNotify(fresh('e'))
    cancelDesktopNotify(fresh('e', { read_at: '2026-09-08T00:00:00Z' }))
    await vi.advanceTimersByTimeAsync(10_000)
    expect(showNotification).not.toHaveBeenCalled()
  })
})

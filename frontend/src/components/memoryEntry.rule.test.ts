/**
 * Rule: the memory store is reached through the Sync panel, and the
 * bookmark that gets you there names a tab that exists.
 *
 * Both halves fail silently, which is why they are pinned here rather than
 * left to review. A second top-level entry point re-opens the split that
 * consolidating `/sync` into Settings closed in 2026-08-04 — and nothing
 * breaks, you just end up with two doors to one room again. And a `tab=`
 * value that drifts out of the `Tab` union doesn't throw: `initialTab()`
 * falls back to `'sync'`, so an old `/memory` bookmark quietly lands on the
 * wrong tab and looks like the feature was removed.
 *
 * Read as source text for the reason given in `api/apiFetch.rule.test.ts`:
 * the claim is about wiring, and mounting the panel would test the mock
 * harness as much as the wiring.
 */
import { describe, expect, it } from 'vitest'

const read = (glob: Record<string, string>) => Object.values(glob)[0]

const routerSrc = read(
  import.meta.glob('../router.ts', { query: '?raw', import: 'default', eager: true }) as Record<string, string>,
)
const appSrc = read(
  import.meta.glob('../App.vue', { query: '?raw', import: 'default', eager: true }) as Record<string, string>,
)
const panelSrc = read(
  import.meta.glob('./SyncSettings.vue', { query: '?raw', import: 'default', eager: true }) as Record<string, string>,
)

describe('memory store entry point', () => {
  it('has no sidebar route of its own — /memory only redirects', () => {
    const memoryRoutes = [...routerSrc.matchAll(/path:\s*'\/memory'[^}]*/g)].map(m => m[0])
    expect(memoryRoutes).toHaveLength(1)
    expect(memoryRoutes[0]).toContain('redirect')
    expect(memoryRoutes[0]).not.toContain('component')
  })

  it('is not linked from the sidebar', () => {
    expect(appSrc).not.toMatch(/to="\/memory"/)
  })

  it('redirects to a tab the Sync panel actually has', () => {
    const redirect = routerSrc.match(/path:\s*'\/memory',\s*redirect:\s*'([^']+)'/)?.[1]
    expect(redirect).toBeTruthy()

    const url = new URL(redirect!, 'http://x')
    expect(url.pathname).toBe('/settings')
    expect(url.searchParams.get('section')).toBe('sync')

    const union = panelSrc.match(/type Tab =([^\n]+)/)?.[1] ?? ''
    const tabs = [...union.matchAll(/'([a-z]+)'/g)].map(m => m[1])
    expect(tabs).toContain('memory')
    expect(tabs).toContain(url.searchParams.get('tab'))
  })

  it('keeps the wire value of the instruction module even though the UI renamed it', () => {
    // The Sync tab's button now reads "Instructions (md)" so it stops
    // colliding with the memory store, but `SyncModule.MEMORY` is what the
    // backend accepts — relabelling must not have touched the value.
    expect(panelSrc).toContain("syncType === 'memory'")
    expect(panelSrc).toContain('Instructions (md)')
  })
})

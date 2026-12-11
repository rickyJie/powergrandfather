/**
 * Rule: the Sessions list fetches its two live sections in ONE request.
 *
 * A request has a ~1.2% chance of landing on a forwarded connection that
 * swallows it, and — measured 2026-09-10 by aligning uvicorn's access log with
 * `perf.log` — the chance is a property of the CONNECTION, not of the query:
 * identical for a 185KB response and a 200B one, and 74% of the time the
 * sibling connections kept working through the same window. So a view
 * assembled from N requests fails N times as often. `/api/sessions` was
 * failing 11.5% while `/api/worktime/live`, at 2.6x the volume, failed 1.7%;
 * the difference is that the list fanned out.
 *
 * The two live sections differ only by `type`, which takes a comma-separated
 * list, so one request returns both and `splitLive` partitions the rows. That
 * is a third of this view's exposure removed for a client-side filter.
 *
 * A rule test rather than a mounted one: the claim is about how many requests
 * leave the browser, which is a property of the source, and mounting a
 * 1700-line view to count them would test the mock harness as much as the
 * view. Sources are read through `import.meta.glob` for the reason given in
 * `api/apiFetch.rule.test.ts`.
 */
import { describe, expect, it } from 'vitest'

const sources = import.meta.glob('./Sessions.vue', {
  query: '?raw',
  import: 'default',
  eager: true,
}) as Record<string, string>

const sessionsView = Object.values(sources)[0] ?? ''

describe('Sessions list fan-out', () => {
  it('has a view to inspect', () => {
    expect(sessionsView.length).toBeGreaterThan(0)
  })

  it('asks for both live types in a single query', () => {
    expect(sessionsView).toContain("type: 'interactive,auto'")
  })

  it('does not fetch the live types separately', () => {
    // The exact strings the two old slices used. Either one coming back means
    // the fan-out was reintroduced.
    expect(sessionsView).not.toContain("LIVE_STATUSES, type: 'interactive' }")
    expect(sessionsView).not.toContain("LIVE_STATUSES, type: 'auto' }")
  })

  it('still renders the two sections separately', () => {
    // The saving must not become a merged section: the partition is what keeps
    // "Active" and "Auto" distinct after the single fetch.
    expect(sessionsView).toContain('function splitLive')
    expect(sessionsView).toContain("r.type === 'auto'")
  })
})

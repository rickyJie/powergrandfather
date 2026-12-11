import { describe, expect, it } from 'vitest'
import { resolveQuotaAgent } from './quotaAgent'

const BOTH = ['claude', 'codex']

describe('resolveQuotaAgent', () => {
  it('follows the page scope, including onto codex', () => {
    // The whole point of the change: switching the page's Agent scope is what
    // moves the quota card, so the card can never disagree with the charts.
    expect(resolveQuotaAgent('claude', BOTH)).toEqual({ agent: 'claude', reason: null })
    expect(resolveQuotaAgent('codex', BOTH)).toEqual({ agent: 'codex', reason: null })
  })

  it('refuses to guess an account for "All agents"', () => {
    // A quota belongs to ONE account. Falling back to claude here would put
    // claude's bars on a page charting every agent's spend, unlabelled.
    expect(resolveQuotaAgent(null, BOTH)).toEqual({ agent: null, reason: 'all-scope' })
  })

  it('reports a scoped adapter that simply has no probe', () => {
    // Each probe is a bespoke TUI scrape, so a registered CLI does not get one
    // by existing — aider is scoped, installed, and unreadable.
    expect(resolveQuotaAgent('aider', BOTH)).toEqual({ agent: null, reason: 'no-probe' })
  })

  it('reports nothing installed ahead of the scope question', () => {
    // With no probe-capable CLI at all, telling the user to pick a different
    // scope sends them somewhere that cannot help. Order is load-bearing.
    expect(resolveQuotaAgent(null, [])).toEqual({ agent: null, reason: 'none-installed' })
    expect(resolveQuotaAgent('claude', [])).toEqual({ agent: null, reason: 'none-installed' })
  })

  it('honours the installed set, not the hardcoded probe list', () => {
    // `usageAgents` is backends ∩ PROBE_AGENTS: scoping to codex on a machine
    // where only claude is installed is a no-probe case, not a codex card.
    expect(resolveQuotaAgent('codex', ['claude'])).toEqual({ agent: null, reason: 'no-probe' })
    expect(resolveQuotaAgent('codex', ['codex'])).toEqual({ agent: 'codex', reason: null })
  })
})

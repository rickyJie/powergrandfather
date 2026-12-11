/**
 * Which account's plan quota does the Tokens page's usage card read?
 *
 * Extracted from `Tokens.vue` because this derivation has already flipped
 * twice — first "follow the page's Agent scope", then "the card picks its own
 * agent", now back — and each flip silently changed what a user sees next to
 * charts that are scoped differently. Two controls answering "which agent" on
 * one page is the worse trade: the card could sit on codex while every number
 * around it was claude's, with nothing on screen saying so. One control, and
 * the three not-applicable cases named rather than collapsed into a blank card.
 */

/** Why no quota can be shown. Each needs a different thing from the user. */
export type QuotaAgentNaReason =
  /** No CLI with a usage probe is installed at all — nothing to configure. */
  | 'none-installed'
  /** Scope is "All agents"; a quota belongs to ONE account, so there is no answer. */
  | 'all-scope'
  /** Scope names an adapter that has no probe (aider, opencode, …). */
  | 'no-probe'

export interface QuotaAgentResolution {
  /** The agent to probe, or null when the panel must be replaced by a reason. */
  agent: string | null
  reason: QuotaAgentNaReason | null
}

/**
 * @param scope        `effectiveAgentScope` — an agent name, or null for "All agents".
 * @param probeAgents  agents whose CLI exposes a quota probe AND is installed.
 */
export function resolveQuotaAgent(
  scope: string | null,
  probeAgents: readonly string[],
): QuotaAgentResolution {
  if (scope && probeAgents.includes(scope)) return { agent: scope, reason: null }
  // Order matters: with nothing installed, "all agents" is not the user's
  // problem to fix, so `none-installed` has to win over `all-scope`.
  if (!probeAgents.length) return { agent: null, reason: 'none-installed' }
  return { agent: null, reason: scope ? 'no-probe' : 'all-scope' }
}

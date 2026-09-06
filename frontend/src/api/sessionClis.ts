/**
 * `/api/session-clis` — agent CLIs the session module can put in a PTY.
 *
 * Deliberately a separate client from `api/backends.ts`. That one describes
 * the two full agents the whole product is built around; this one describes a
 * strictly weaker thing — spawnable, and nothing else. Merging them into one
 * list would erase the distinction exactly where the user is choosing.
 */
import { http } from './client'

export type SessionCliKind = 'external' | 'launcher'

export interface SessionCli {
  id: string
  label: string
  kind: SessionCliKind
  bins: string[]
  vendor: string | null
  homepage: string | null
  install: Record<string, string>
  caveat: string | null
  /** How well-attested the binary name is: high | medium | low | user. */
  confidence: string
  /** Launchers only: which core agents this may wrap. */
  wraps: string[]
  user_defined: boolean
  /** Whether the New Session picker offers it. Not whether it can be spawned. */
  enabled: boolean
  installed: boolean
  path: string | null
  evidence: string[]
  capabilities: string[]
}

export interface CustomCliPayload {
  id: string
  label?: string
  kind?: SessionCliKind
  bin: string
  argv?: string[]
  wraps?: string[]
  homepage?: string
  caveat?: string
}

export async function listSessionClis(): Promise<SessionCli[]> {
  const r = await http.get<{ items: SessionCli[] }>('/api/session-clis')
  return r.data.items
}

/** Executable names found in agent-CLI install dirs that the catalogue lacks. */
export async function discoverSessionClis(): Promise<string[]> {
  const r = await http.get<{ candidates: string[] }>('/api/session-clis/discover')
  return r.data.candidates
}

export async function setSessionCliEnabled(id: string, enabled: boolean) {
  await http.patch(`/api/session-clis/${encodeURIComponent(id)}`, { enabled })
}

export async function addSessionCli(payload: CustomCliPayload): Promise<SessionCli> {
  const r = await http.post<SessionCli>('/api/session-clis', payload)
  return r.data
}

export async function deleteSessionCli(id: string) {
  await http.delete(`/api/session-clis/${encodeURIComponent(id)}`)
}

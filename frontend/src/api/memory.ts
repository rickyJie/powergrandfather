import { http } from './client'

export type MemoryKind = 'feedback' | 'project' | 'user' | 'reference'

/**
 * Per-agent delivery state. 'synced' means the agent holds exactly this
 * content; anything else is a sentinel from the sync subsystem
 * ('UNSUPPORTED' | 'UNKNOWN' | 'DIVERGED:<hex>') or a stale hash. The
 * backend derives this — the raw column stores hashes, which say nothing
 * to a UI on their own.
 */
export type MemorySyncState = Record<string, string>

export type MemoryRow = {
  id: number
  key: string
  title: string
  summary: string
  body: string
  kind: MemoryKind
  project_cwd: string | null
  origin: string
  origin_ref: string | null
  share_scope: string[]
  sync_state: MemorySyncState
  archived_at: string | null
  created_at: string | null
  updated_at: string | null
}

export type MemoryCandidate = {
  proposed_key: string
  title: string
  summary: string
  body: string
  kind: MemoryKind
  project_cwd: string
  origin_ref: string | null
  already_imported: boolean
  existing_key: string | null
}

export type MemoryPushResult = {
  agent: string
  status: string
  detail?: string
  written?: string[]
  pruned?: string[]
  entries?: number
  removed?: number
}

/**
 * Scheduled-delivery state, mirroring `SyncTickScheduler`. `scheduled` is
 * the one the UI should branch on: `enabled` alone can be true while every
 * module's interval is 0, which is what Auto-sync OFF writes.
 */
export type MemoryAutoState = {
  enabled: boolean
  interval_minutes: number
  scheduled: boolean
}

export const memoryApi = {
  list: async (params?: {
    project_cwd?: string
    kind?: MemoryKind
    origin?: string
    include_archived?: boolean
  }): Promise<{ items: MemoryRow[]; auto: MemoryAutoState }> =>
    (await http.get('/api/memory', { params })).data,

  create: async (body: {
    title: string
    summary: string
    body: string
    kind?: MemoryKind
    project_cwd?: string | null
    share_scope?: string[]
  }): Promise<MemoryRow> => (await http.post('/api/memory', body)).data,

  patch: async (
    id: number,
    body: Partial<Pick<MemoryRow, 'title' | 'summary' | 'body' | 'kind' | 'project_cwd' | 'share_scope'>>,
  ): Promise<MemoryRow> => (await http.patch(`/api/memory/${id}`, body)).data,

  /** Archives rather than hard-deletes; the next fanout strips the copies. */
  archive: async (id: number): Promise<{ ok: boolean; archived: MemoryRow }> =>
    (await http.delete(`/api/memory/${id}`)).data,

  sync: async (agent?: string): Promise<{ results: MemoryPushResult[] }> =>
    (await http.post('/api/memory/sync', null, { params: agent ? { agent } : undefined })).data,

  ingest: async (
    agent: string,
    project_cwd: string,
  ): Promise<{ agent: string; project_cwd: string; candidates: MemoryCandidate[] }> =>
    (await http.post('/api/memory/ingest', null, { params: { agent, project_cwd } })).data,

  ingestConfirm: async (body: {
    agent: string
    project_cwd: string
    origin_refs: string[]
    share_scope?: string[]
  }): Promise<{ created: MemoryRow[] }> =>
    (await http.post('/api/memory/ingest/confirm', body)).data,
}

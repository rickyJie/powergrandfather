/** Canonical ACP conversation projection. Kept in sync with mobile's copy. */
export interface AcpItem {
  id: string
  turn_id: string | null
  parent_item_id?: string | null
  kind: string
  role: string | null
  scope?: string
  phase: string
  revision: number
  ordinal: number
  content: Record<string, unknown>
  preview_text?: string | null
  created_at?: string | null
  updated_at?: string | null
}

export interface AcpTurn {
  id: string
  state: string
  runtime_epoch?: number
  turn_usage?: Record<string, number | null> | null
  raw_usage?: Record<string, unknown> | null
  created_at?: string | null
  started_at?: string | null
  ended_at?: string | null
}

export interface AcpInteraction {
  id: string
  binding_id: string
  runtime_epoch: number
  revision: number
  kind: string
  state: string
  payload: Record<string, unknown>
  created_at?: string | null
}

export interface AcpCommand {
  id: string
  client_msg_id: string
  kind: string
  state: string
  payload?: Record<string, unknown>
  error?: string | null
  runtime_epoch?: number
}

export interface AcpSnapshot {
  conversation_id: string
  stream_seq: number
  items: AcpItem[]
  turns: AcpTurn[]
  next_before_ordinal: number | null
  session_usage: Record<string, number | string | null> | null
  pending_interactions: AcpInteraction[]
  recent_commands: AcpCommand[]
}

export interface AcpChange {
  stream_seq: number
  type: string
  item_id?: string | null
  turn_id?: string | null
  payload: Record<string, unknown>
}

export interface AcpState {
  items: Map<string, AcpItem>
  turns: Map<string, AcpTurn>
  interactions: Map<string, AcpInteraction>
  commands: Map<string, AcpCommand>
  sessionUsage: AcpSnapshot['session_usage']
  streamSeq: number
  nextBeforeOrdinal: number | null
}

export function newAcpState(): AcpState {
  return {
    items: new Map(), turns: new Map(), interactions: new Map(),
    commands: new Map(), sessionUsage: null, streamSeq: 0,
    nextBeforeOrdinal: null,
  }
}

export function seedAcpState(state: AcpState, snapshot: AcpSnapshot): void {
  state.items.clear()
  state.turns.clear()
  state.interactions.clear()
  state.commands.clear()
  for (const item of snapshot.items) state.items.set(item.id, item)
  for (const turn of snapshot.turns) state.turns.set(turn.id, turn)
  for (const interaction of snapshot.pending_interactions) {
    state.interactions.set(interaction.id, interaction)
  }
  for (const command of snapshot.recent_commands) state.commands.set(command.id, command)
  state.sessionUsage = snapshot.session_usage
  state.streamSeq = snapshot.stream_seq
  state.nextBeforeOrdinal = snapshot.next_before_ordinal
}

/** Older pages add rows without moving the live change cursor backwards. */
export function mergeOlderAcpPage(state: AcpState, page: AcpSnapshot): void {
  for (const item of page.items) {
    const current = state.items.get(item.id)
    if (!current || item.revision > current.revision) state.items.set(item.id, item)
  }
  for (const turn of page.turns) {
    if (!state.turns.has(turn.id)) state.turns.set(turn.id, turn)
  }
  state.nextBeforeOrdinal = page.next_before_ordinal
}

/** History pages arrive newest first, so Map insertion order is not turn order. */
export function latestAcpTurnUsage(state: AcpState): AcpTurn['turn_usage'] {
  let latestOrdinal = -1
  let latest: AcpTurn['turn_usage'] = null
  for (const item of state.items.values()) {
    if (!item.turn_id || item.ordinal <= latestOrdinal) continue
    const usage = state.turns.get(item.turn_id)?.turn_usage
    if (!usage) continue
    latestOrdinal = item.ordinal
    latest = usage
  }
  return latest
}

const object = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : {}

/** Returns false on a sequence gap; callers reload a snapshot in that case. */
export function applyAcpChanges(state: AcpState, changes: AcpChange[]): boolean {
  for (const change of changes) {
    if (change.stream_seq <= state.streamSeq) continue
    if (change.stream_seq !== state.streamSeq + 1) return false
    const payload = change.payload
    if (change.type === 'item.upsert' && change.item_id) {
      const old = state.items.get(change.item_id)
      const revision = Number(payload.revision ?? old?.revision ?? 0)
      if (!old || revision >= old.revision) {
        state.items.set(change.item_id, {
          id: change.item_id,
          turn_id: (payload.turn_id as string | null | undefined) ?? change.turn_id ?? old?.turn_id ?? null,
          parent_item_id: (payload.parent_item_id as string | null | undefined) ?? old?.parent_item_id,
          kind: String(payload.kind ?? old?.kind ?? 'message'),
          role: (payload.role as string | null | undefined) ?? old?.role ?? null,
          scope: String(payload.scope ?? old?.scope ?? 'root'),
          phase: String(payload.phase ?? old?.phase ?? 'complete'),
          revision,
          ordinal: Number(payload.ordinal ?? old?.ordinal ?? Number.MAX_SAFE_INTEGER),
          content: object(payload.content ?? old?.content),
          preview_text: (payload.preview_text as string | null | undefined) ?? old?.preview_text,
          created_at: old?.created_at,
          updated_at: change.payload.updated_at as string | null | undefined ?? old?.updated_at,
        })
      }
    } else if (change.type === 'item.tombstone' && change.item_id) {
      state.items.delete(change.item_id)
    } else if (change.type === 'turn.created' || change.type === 'turn.update') {
      const id = change.turn_id
      if (id) {
        const old = state.turns.get(id)
        state.turns.set(id, {
          ...old, id,
          state: String(payload.state ?? old?.state ?? 'running'),
          runtime_epoch: Number(payload.runtime_epoch ?? old?.runtime_epoch ?? 0),
          turn_usage: (payload.turn_usage as AcpTurn['turn_usage']) ?? old?.turn_usage,
          raw_usage: (payload.raw_usage as AcpTurn['raw_usage']) ?? old?.raw_usage,
        })
      }
    } else if (change.type === 'interaction.created') {
      const id = payload.interaction_id
      if (typeof id === 'string') {
        state.interactions.set(id, {
          id, binding_id: String(payload.binding_id ?? ''),
          runtime_epoch: Number(payload.runtime_epoch ?? 0),
          revision: Number(payload.revision ?? 1),
          kind: String(payload.kind ?? ''), state: String(payload.state ?? 'pending'),
          payload: object(payload.payload),
        })
      }
    } else if (change.type === 'interaction.update') {
      const id = payload.interaction_id
      if (typeof id === 'string') {
        const old = state.interactions.get(id)
        if (old) {
          const next = { ...old, revision: Number(payload.revision ?? old.revision),
            state: String(payload.state ?? old.state) }
          if (next.state === 'pending') state.interactions.set(id, next)
          else state.interactions.delete(id)
        }
      }
    } else if (change.type === 'command.created') {
      const id = payload.command_id
      if (typeof id === 'string') {
        state.commands.set(id, {
          id, client_msg_id: String(payload.client_msg_id ?? ''),
          kind: String(payload.kind ?? 'prompt'), state: String(payload.state ?? 'accepted'),
          payload: object(payload.payload), runtime_epoch: Number(payload.runtime_epoch ?? 0),
        })
      }
    } else if (change.type === 'command.update') {
      const id = payload.command_id
      if (typeof id === 'string') {
        const old = state.commands.get(id)
        state.commands.set(id, {
          id, client_msg_id: String(payload.client_msg_id ?? old?.client_msg_id ?? ''),
          kind: old?.kind ?? 'prompt', state: String(payload.state ?? old?.state ?? ''),
          payload: old?.payload, error: payload.error as string | null | undefined,
          runtime_epoch: Number(payload.runtime_epoch ?? old?.runtime_epoch ?? 0),
        })
      }
    } else if (change.type === 'usage.update') {
      state.sessionUsage = payload.usage as AcpState['sessionUsage'] ?? null
    }
    state.streamSeq = change.stream_seq
  }
  return true
}

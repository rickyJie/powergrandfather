import { http } from './client'
import type { AcpInteraction, AcpSnapshot } from '../lib/acpConversation'

const base = (sid: string) => `/api/sessions/${encodeURIComponent(sid)}/conversation`

export function newAcpMessageId(): string {
  return typeof crypto !== 'undefined' && 'randomUUID' in crypto
    ? crypto.randomUUID()
    : `acp-${Date.now()}-${Math.random().toString(36).slice(2)}`
}

export const acpApi = {
  snapshot: async (sid: string, beforeOrdinal?: number) => {
    const { data } = await http.get<AcpSnapshot>(`${base(sid)}/snapshot`, {
      params: beforeOrdinal ? { before_ordinal: beforeOrdinal } : undefined,
    })
    return data
  },
  send: async (sid: string, text: string, clientMsgId: string) => {
    const { data } = await http.post<{
      accepted: boolean; deduplicated: boolean; command_id: string; state: string
    }>(`/api/sessions/${encodeURIComponent(sid)}/message`, {
      text, client_msg_id: clientMsgId,
    }, { __idempotent: true } as Parameters<typeof http.post>[2] & { __idempotent: boolean })
    return data
  },
  answer: async (sid: string, interaction: AcpInteraction, response: Record<string, unknown>) => {
    const { data } = await http.post<AcpInteraction>(
      `${base(sid)}/interactions/${encodeURIComponent(interaction.id)}/answer`,
      { revision: interaction.revision, response },
    )
    return data
  },
  cancel: async (sid: string) => {
    await http.post(`${base(sid)}/cancel`)
  },
  streamPath: (sid: string, after: number) => `${base(sid)}/stream?after=${after}`,
}

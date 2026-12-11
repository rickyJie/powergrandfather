import { describe, expect, it } from 'vitest'
import { applyAcpChanges, latestAcpTurnUsage, mergeOlderAcpPage, newAcpState, seedAcpState,
  type AcpSnapshot } from '../../frontend/src/lib/acpConversation'
import { buildWsUrl } from '../../frontend/src/api/ws'

const snapshot = (): AcpSnapshot => ({
  conversation_id: 'conversation', stream_seq: 5,
  items: [{ id: 'reply', turn_id: 'turn', kind: 'message', role: 'assistant',
    phase: 'streaming', revision: 1, ordinal: 2, content: { text: 'hel' } }],
  turns: [{ id: 'turn', state: 'running' }],
  next_before_ordinal: 2, session_usage: null,
  pending_interactions: [], recent_commands: [],
})

describe('ACP mobile WebSocket URL', () => {
  it('preserves the change cursor while adding the access token', () => {
    localStorage.setItem('csm_access_token', 'sample token')
    try {
      const url = new URL(buildWsUrl('/api/sessions/sid/conversation/stream?after=10'))
      expect(url.searchParams.get('after')).toBe('10')
      expect(url.searchParams.get('token')).toBe('sample token')
    } finally {
      localStorage.removeItem('csm_access_token')
    }
  })
})

describe('ACP snapshot and change cursor', () => {
  it('keeps the newest usage when an older page is loaded later', () => {
    const state = newAcpState()
    seedAcpState(state, {
      ...snapshot(), items: [{ ...snapshot().items[0], ordinal: 20 }],
      turns: [{ id: 'turn', state: 'completed', turn_usage: {
        total_tokens: 20, input_tokens: 8, output_tokens: 12,
      } }],
    })
    mergeOlderAcpPage(state, {
      ...snapshot(), items: [{ ...snapshot().items[0], id: 'older',
        turn_id: 'older-turn', ordinal: 10 }],
      turns: [{ id: 'older-turn', state: 'completed', turn_usage: {
        total_tokens: 10, input_tokens: 4, output_tokens: 6,
      } }],
    })
    expect(latestAcpTurnUsage(state)?.total_tokens).toBe(20)
  })

  it('keeps live revisions while older history is paged and reconnect events replay', () => {
    const state = newAcpState()
    seedAcpState(state, snapshot())
    mergeOlderAcpPage(state, {
      ...snapshot(), stream_seq: 20, next_before_ordinal: null,
      items: [{ id: 'user', turn_id: 'turn', kind: 'message', role: 'user',
        phase: 'complete', revision: 1, ordinal: 1, content: { text: 'hi' } }],
    })
    expect(state.streamSeq).toBe(5)
    expect(state.items.has('user')).toBe(true)

    const changes = [
      { stream_seq: 6, type: 'item.upsert', item_id: 'reply', payload: {
        revision: 2, phase: 'complete', content: { text: 'hello' }, ordinal: 2,
      } },
      { stream_seq: 7, type: 'turn.update', turn_id: 'turn', payload: {
        state: 'completed', turn_usage: { total_tokens: 9, input_tokens: 4, output_tokens: 5 },
      } },
      { stream_seq: 8, type: 'usage.update', payload: {
        usage: { context_used: 14, context_size: 100 },
      } },
      { stream_seq: 9, type: 'interaction.created', payload: {
        interaction_id: 'permission', binding_id: 'binding', runtime_epoch: 1,
        revision: 1, kind: 'session/request_permission', state: 'pending', payload: {},
      } },
      { stream_seq: 10, type: 'interaction.update', payload: {
        interaction_id: 'permission', revision: 2, state: 'answered',
      } },
    ]
    expect(applyAcpChanges(state, changes)).toBe(true)
    expect(state.items.get('reply')?.content.text).toBe('hello')
    expect(state.turns.get('turn')?.turn_usage?.total_tokens).toBe(9)
    expect(state.sessionUsage?.context_used).toBe(14)
    expect(state.interactions.size).toBe(0)
    expect(state.streamSeq).toBe(10)
    expect(applyAcpChanges(state, changes)).toBe(true)
    expect(applyAcpChanges(state, [{ stream_seq: 12, type: 'usage.update', payload: {} }])).toBe(false)
    expect(state.streamSeq).toBe(10)
  })
})

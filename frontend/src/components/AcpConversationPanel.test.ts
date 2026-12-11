import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import AcpConversationPanel from './AcpConversationPanel.vue'
import { acpApi } from '../api/acp'

vi.mock('../api/acp', () => ({
  newAcpMessageId: () => 'client-one',
  acpApi: {
    snapshot: vi.fn(), send: vi.fn(), answer: vi.fn(), cancel: vi.fn(),
    streamUrl: () => 'ws://localhost/acp',
  },
}))

class FakeSocket {
  static OPEN = 1
  readyState = 1
  onopen: (() => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  send = vi.fn()
  close = vi.fn()
}

afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks() })

describe('ACP desktop conversation', () => {
  it('renders stored history and usage, answers permission and sends one idempotent prompt', async () => {
    vi.stubGlobal('WebSocket', FakeSocket)
    vi.mocked(acpApi.snapshot).mockResolvedValue({
      conversation_id: 'conversation', stream_seq: 3,
      items: [{ id: 'assistant', turn_id: 'turn', kind: 'message', role: 'assistant',
        phase: 'complete', revision: 1, ordinal: 1, content: { text: 'hello' } }],
      turns: [{ id: 'turn', state: 'completed', turn_usage: {
        total_tokens: 9, input_tokens: 4, output_tokens: 5,
      } }],
      next_before_ordinal: null,
      session_usage: { context_used: 14, context_size: 100 },
      pending_interactions: [{
        id: 'permission', binding_id: 'binding', runtime_epoch: 1, revision: 1,
        kind: 'session/request_permission', state: 'pending',
        payload: { toolCall: { title: 'Read file' }, options: [{
          optionId: 'allow-once', name: 'Allow once', kind: 'allow_once',
        }] },
      }],
      recent_commands: [],
    })
    vi.mocked(acpApi.answer).mockResolvedValue({
      id: 'permission', binding_id: 'binding', runtime_epoch: 1, revision: 2,
      kind: 'session/request_permission', state: 'answered', payload: {},
    })
    vi.mocked(acpApi.send).mockResolvedValue({
      accepted: true, deduplicated: false, command_id: 'command', state: 'accepted',
    })
    const wrapper = mount(AcpConversationPanel, {
      props: { sid: 'session', status: 'idle', features: ['cancel_turn'] },
      global: { stubs: { ChatMessage: {
        props: ['text'], template: '<div class="message-stub">{{ text }}</div>',
      } } },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('hello')
    expect(wrapper.text()).toContain('Last turn 9 tokens')
    expect(wrapper.text()).toContain('Context 14 / 100')
    await wrapper.find('.acp-interaction button').trigger('click')
    await flushPromises()
    expect(acpApi.answer).toHaveBeenCalledWith('session', expect.objectContaining({ id: 'permission' }), {
      outcome: { outcome: 'selected', optionId: 'allow-once' },
    })
    await wrapper.find('textarea[aria-label="Message"]').setValue('next question')
    await wrapper.find('.acp-composer button:last-child').trigger('click')
    await flushPromises()
    expect(acpApi.send).toHaveBeenCalledWith('session', 'next question', 'client-one')
    wrapper.unmount()
  })
})

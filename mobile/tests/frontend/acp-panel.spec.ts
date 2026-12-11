import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import AcpConversationPanel from '../../frontend/src/components/AcpConversationPanel.vue'
import { acpApi } from '../../frontend/src/api/acp'

vi.mock('../../frontend/src/api/acp', () => ({
  newAcpMessageId: () => 'client-mobile',
  acpApi: {
    snapshot: vi.fn(), send: vi.fn(), answer: vi.fn(), cancel: vi.fn(),
    streamPath: () => '/api/sessions/s/conversation/stream?after=2',
  },
}))
vi.mock('../../frontend/src/api/ws', () => ({
  ChatWebSocket: class { close() {} },
}))

afterEach(() => vi.clearAllMocks())

describe('ACP mobile conversation', () => {
  it('shows canonical history and sends a prompt through the ACP API', async () => {
    vi.mocked(acpApi.snapshot).mockResolvedValue({
      conversation_id: 'conversation', stream_seq: 2,
      items: [{ id: 'reply', turn_id: 'turn', kind: 'message', role: 'assistant',
        phase: 'complete', revision: 1, ordinal: 1, content: { text: 'mobile reply' } }],
      turns: [{ id: 'turn', state: 'completed', turn_usage: {
        total_tokens: 6, input_tokens: 2, output_tokens: 4,
      } }],
      next_before_ordinal: null,
      session_usage: { context_used: 10, context_size: 100 },
      pending_interactions: [], recent_commands: [],
    })
    vi.mocked(acpApi.send).mockResolvedValue({
      accepted: true, deduplicated: false, command_id: 'command', state: 'accepted',
    })
    const wrapper = mount(AcpConversationPanel, {
      props: { sid: 'session', status: 'idle', features: ['history'] },
      global: { stubs: { MessageBubble: {
        props: ['text'], template: '<div class="message-stub">{{ text }}</div>',
      } } },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('mobile reply')
    expect(wrapper.text()).toContain('Last turn 6 tokens')
    await wrapper.find('textarea[aria-label="Message"]').setValue('hello from phone')
    await wrapper.find('.acp-composer button:last-child').trigger('click')
    await flushPromises()
    expect(acpApi.send).toHaveBeenCalledWith('session', 'hello from phone', 'client-mobile')
    wrapper.unmount()
  })
})

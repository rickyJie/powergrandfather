import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import Vant from 'vant'
import NewSessionModal from '../../frontend/src/components/NewSessionModal.vue'
import { listBackends } from '../../frontend/src/api/backends'
import { sessionsApi } from '../../frontend/src/api/sessions'

vi.mock('../../frontend/src/api/backends', () => ({ listBackends: vi.fn() }))

afterEach(() => vi.restoreAllMocks())

describe('mobile ACP session creation', () => {
  it('offers installed ACP agents and starts Cursor with the structured profile', async () => {
    setActivePinia(createPinia())
    vi.mocked(listBackends).mockResolvedValue([
      { name: 'claude', display_name: 'Claude', enabled: true,
        status: { usable: true, capabilities: ['transcript'] } },
      { name: 'cursor-agent', display_name: 'Cursor Agent', enabled: true,
        status: { usable: true, capabilities: ['interactive_stream'] },
        runtime_profiles: [
          { id: 'acp-v1', label: 'Structured chat', control: 'acp', recommended: true,
            features: ['structured_messages', 'history', 'resume'] },
          { id: 'terminal-v1', label: 'Terminal', control: 'pty', recommended: false,
            features: ['raw_terminal'] },
        ] },
      { name: 'opencode', display_name: 'OpenCode', enabled: true,
        status: { usable: true, capabilities: ['interactive_stream'] },
        runtime_profiles: [{ id: 'acp-v1', label: 'Structured chat', control: 'acp',
          recommended: false, features: ['structured_messages'] },
          { id: 'terminal-v1', label: 'Terminal', control: 'pty', recommended: true,
            features: ['raw_terminal', 'resume'] }] },
    ])
    const create = vi.spyOn(sessionsApi, 'create').mockResolvedValue({
      id: 'new-session', status: 'starting', cwd: '/repo', agent: 'cursor-agent',
    } as never)
    const wrapper = mount(NewSessionModal, {
      props: { show: true }, global: { plugins: [Vant] },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('Cursor Agent')
    expect(wrapper.text()).toContain('OpenCode')
    const cursor = wrapper.findAll('.van-radio').find((radio) => radio.text().includes('Cursor Agent'))
    expect(cursor).toBeDefined()
    await cursor!.trigger('click')
    await flushPromises()
    await wrapper.find('input[placeholder="/absolute/path/to/project"]').setValue('/repo')
    await wrapper.find('.modal-footer button').trigger('click')
    await flushPromises()
    expect(create).toHaveBeenCalledWith(expect.objectContaining({
      cwd: '/repo', agent: 'cursor-agent', profile_id: 'acp-v1', start_async: true,
    }))
    const opencode = wrapper.findAll('.van-radio').find((radio) => radio.text().includes('OpenCode'))
    await opencode!.trigger('click')
    await flushPromises()
    await wrapper.find('input[placeholder="/absolute/path/to/project"]').setValue('/repo')
    await wrapper.find('.modal-footer button').trigger('click')
    await flushPromises()
    expect(create).toHaveBeenLastCalledWith(expect.objectContaining({
      cwd: '/repo', agent: 'opencode', profile_id: 'acp-v1', start_async: true,
    }))
    wrapper.unmount()
  })
})

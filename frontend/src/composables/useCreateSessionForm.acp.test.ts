import { beforeEach, describe, expect, it } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import { useBackendsStore } from '../stores/backends'
import type { Backend } from '../api/backends'
import { useCreateSessionForm } from './useCreateSessionForm'

const cursor = {
  name: 'cursor-agent', display_name: 'Cursor Agent', icon: 'C', color: '#000', enabled: true,
  status: { installed: true, authenticated: true, version: '1', error: null,
    capabilities: [], usable: true },
  default_argv: 'cursor-agent', flags_schema: [],
  runtime_profiles: [
    { schema_version: 1, id: 'acp-v1', label: 'Structured chat', control: 'acp',
      events: 'acp', command: ['cursor-agent', 'acp'], features: ['structured_messages'],
      recommended: true },
    { schema_version: 1, id: 'terminal-v1', label: 'Terminal', control: 'pty',
      events: 'none', command: ['cursor-agent'], features: ['raw_terminal'],
      recommended: false },
  ],
} satisfies Backend

async function payloadOf(form: ReturnType<typeof useCreateSessionForm>) {
  let payload: unknown
  await form.submit(async value => { payload = value; return {} as never })
  return payload as Record<string, unknown>
}

describe('useCreateSessionForm — terminal profiles', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    useBackendsStore().items = [cursor]
  })

  it('selects terminal even when the backend recommends ACP', async () => {
    const form = useCreateSessionForm()
    form.setExplicitAgent('cursor-agent')
    await nextTick()
    expect(form.profileId.value).toBe('terminal-v1')
    expect(form.terminalProfiles.value.map(profile => profile.id)).toEqual(['terminal-v1'])
    form.argv.value = 'cursor-agent --extra'
    form.launcher.value = 'stepcode'
    expect(await payloadOf(form)).toMatchObject({
      agent: 'cursor-agent', profile_id: 'terminal-v1',
      argv: ['cursor-agent', '--extra'], launcher: 'stepcode',
    })
  })

  it('keeps terminal mode available when explicitly selected', async () => {
    const form = useCreateSessionForm()
    form.setExplicitAgent('cursor-agent')
    await nextTick()
    form.profileId.value = 'terminal-v1'
    form.argv.value = 'cursor-agent'
    expect(await payloadOf(form)).toMatchObject({
      profile_id: 'terminal-v1', argv: ['cursor-agent'],
    })
  })
})

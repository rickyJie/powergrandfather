/**
 * AgentSelector splits its options into full agents and terminal-only CLIs.
 *
 * The split is derived from the backend-declared `transcript` capability, NOT
 * from a name list, so a newly catalogued CLI lands in the right group without
 * this component being touched. Asserting that here is what keeps the next
 * adapter from quietly landing in the wrong bucket — the two groups make very
 * different promises, and the difference is invisible once you have picked.
 */
import { beforeEach, describe, expect, it } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import AgentSelector from './AgentSelector.vue'
import { useBackendsStore } from '../stores/backends'
import { useSessionClisStore } from '../stores/sessionClis'

function backend(name: string, capabilities: string[]) {
  return {
    name,
    display_name: name,
    icon: name[0].toUpperCase(),
    color: '#888',
    enabled: true,
    status: {
      installed: true, authenticated: true, version: null, error: null,
      capabilities, usable: true,
    },
    default_argv: name,
    flags_schema: [],
  } as any
}

async function mountWith(items: any[], clis: any[] = []) {
  const backends = useBackendsStore()
  backends.items = items
  backends.loaded = true
  const cliStore = useSessionClisStore()
  cliStore.items = clis as any
  cliStore.loaded = true
  const wrapper = mount(AgentSelector, { props: { modelValue: null } })
  await wrapper.vm.$nextTick()
  return wrapper
}

describe('AgentSelector grouping', () => {
  beforeEach(() => { setActivePinia(createPinia()) })

  it('puts transcript-bearing adapters under the full-agent group', async () => {
    const w = await mountWith([
      backend('claude', ['transcript', 'resume_session']),
      backend('aider', []),
    ])
    const groups = w.findAll('optgroup')
    expect(groups).toHaveLength(2)
    expect(groups[0].attributes('label')).toContain('full session')
    expect(groups[0].findAll('option').map(o => o.attributes('value'))).toEqual(['claude'])
  })

  it('groups native terminal CLIs without falsely declaring resume unavailable', async () => {
    const w = await mountWith([
      backend('claude', ['transcript']),
      backend('aider', []),
      backend('opencode', ['interactive_stream', 'resume_session']),
    ])
    const label = w.findAll('optgroup')[1].attributes('label') ?? ''
    expect(label).toMatch(/terminal/i)
    expect(label).not.toMatch(/no .*resume/i)
    expect(w.findAll('optgroup')[1].findAll('option').map(o => o.attributes('value')))
      .toContain('opencode')
  })

  it('renders no second group when only full agents exist', async () => {
    const w = await mountWith([
      backend('claude', ['transcript']),
      backend('codex', ['transcript']),
    ])
    const groups = w.findAll('optgroup')
    expect(groups).toHaveLength(1)
    expect(groups[0].findAll('option')).toHaveLength(2)
  })

  it('hides a terminal CLI the user disabled in Settings', async () => {
    const w = await mountWith(
      [backend('claude', ['transcript']), backend('aider', [])],
      [{ id: 'aider', enabled: false }],
    )
    expect(w.findAll('optgroup')).toHaveLength(1)
    expect(w.text()).not.toContain('aider')
  })

  it('still shows a terminal CLI absent from the catalogue', async () => {
    // "No opinion recorded" is not "hidden" — the gemini mock has no
    // catalogue row and must stay selectable.
    const w = await mountWith(
      [backend('claude', ['transcript']), backend('gemini', [])],
      [{ id: 'aider', enabled: false }],
    )
    expect(w.findAll('optgroup')).toHaveLength(2)
    expect(w.text()).toContain('gemini')
  })
})

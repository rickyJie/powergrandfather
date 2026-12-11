import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import type { SessionRow } from '../api/sessions'
import SessionTreeNode from './SessionTreeNode.vue'

function historyRow(overrides: Partial<SessionRow> = {}) {
  const session = {
    id: 'latest-opencode', title: '123', agent: 'opencode', cwd: '/repo',
    status: 'exited', external_session_id: 'ses_original', superseded_by: null,
    jsonl_present: false, started_at: '2026-10-12T07:32:30Z',
    ended_at: '2026-10-12T07:32:38Z', exit_code: 0,
    ...overrides,
  } as SessionRow
  return mount(SessionTreeNode, {
    props: {
      node: { name: '123', fullPath: session.id, isLeaf: true, session, children: [] },
      activeSid: undefined, depth: 0, isOpen: () => true, toggleFolder: () => {},
      leavesCount: () => 1, stateTag: value => value, isWaitingAuth: () => false,
      formatTime: () => 'now', leafMode: 'history',
    },
    global: { stubs: { AgentBadge: true } },
  })
}

describe('History native OpenCode Resume', () => {
  it.each(['opencode', 'cursor-agent', 'pi'])('enables %s Resume without a Claude/Codex transcript and emits the correct row ID', async (agent) => {
    const wrapper = historyRow({ agent })
    const button = wrapper.get<HTMLButtonElement>('.hist-resume-btn')
    expect(button.element.disabled).toBe(false)
    expect(button.attributes('title')).toContain(`Resume ${agent}`)
    await button.trigger('click')
    expect(wrapper.emitted('resume')?.[0][0]).toBe('latest-opencode')
    expect(wrapper.emitted('select')).toBeUndefined()
  })

  it('disables old records without a native ID and explains why', () => {
    const button = historyRow({ external_session_id: null }).get<HTMLButtonElement>('.hist-resume-btn')
    expect(button.element.disabled).toBe(true)
    expect(button.attributes('title')).toContain('No OpenCode native session ID')
  })

  it('disables an already resumed predecessor and points to its successor', () => {
    const button = historyRow({ superseded_by: 'new-row' }).get<HTMLButtonElement>('.hist-resume-btn')
    expect(button.element.disabled).toBe(true)
    expect(button.attributes('title')).toContain('already resumed')
  })
})

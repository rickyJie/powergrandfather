import { describe, expect, it } from 'vitest'
import { shouldResumeInTerminal, type SessionRow } from './sessions'

describe('resume terminal conversion', () => {
  it('does not request conversion for an existing OpenCode PTY', () => {
    const row = { agent: 'opencode', runtime: { control: 'pty' } } as SessionRow
    expect(shouldResumeInTerminal(row)).toBe(false)
  })

  it('retains terminal conversion for supported ACP sessions', () => {
    for (const agent of ['opencode', 'cursor-agent', 'pi']) {
      const row = { agent, runtime: { control: 'acp' } } as SessionRow
      expect(shouldResumeInTerminal(row)).toBe(true)
    }
  })

  it('does not assume a terminal conversion for missing runtime or other agents', () => {
    expect(shouldResumeInTerminal({ agent: 'opencode' } as SessionRow)).toBe(false)
    expect(shouldResumeInTerminal({ agent: 'claude', runtime: { control: 'acp' } } as SessionRow)).toBe(false)
    expect(shouldResumeInTerminal(undefined)).toBe(false)
  })
})

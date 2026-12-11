/**
 * "Allow background mode" on the New Session form — off unless asked for.
 * A backgrounded claude runs under Claude's own daemon, out of CSM's reach.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('./useEffectiveAgent', () => ({
  useEffectiveAgent: (explicit: { value: string | null }) => ({
    get value() { return explicit.value ?? 'claude' },
  }),
}))
vi.mock('./useBackend', () => ({
  useBackend: () => ({ value: null }),
}))

import { useCreateSessionForm } from './useCreateSessionForm'

async function payloadOf(form: ReturnType<typeof useCreateSessionForm>) {
  const seen: any[] = []
  await form.submit(async (p) => { seen.push(p); return {} as any })
  return seen[0]
}

describe('useCreateSessionForm — background mode', () => {
  beforeEach(() => { setActivePinia(createPinia()) })

  it('is off and omitted by default', async () => {
    const form = useCreateSessionForm()
    form.cwd.value = '/tmp'
    expect(form.allowBackground.value).toBe(false)
    expect((await payloadOf(form)).allow_background).toBeUndefined()
  })

  it('is sent when opted in for claude', async () => {
    const form = useCreateSessionForm()
    form.cwd.value = '/tmp'
    form.allowBackground.value = true
    expect((await payloadOf(form)).allow_background).toBe(true)
  })

  it('is not sent for another agent', async () => {
    const form = useCreateSessionForm()
    form.cwd.value = '/tmp'
    form.allowBackground.value = true
    form.setExplicitAgent('codex')
    expect((await payloadOf(form)).allow_background).toBeUndefined()
  })

  it('does not carry into "create another"', () => {
    const form = useCreateSessionForm()
    form.allowBackground.value = true
    form.reset()
    expect(form.allowBackground.value).toBe(false)
  })
})

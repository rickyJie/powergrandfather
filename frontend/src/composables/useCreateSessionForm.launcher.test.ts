/**
 * Launcher field on the New Session form.
 *
 * Launcher is orthogonal to agent — it wraps the SAME agent binary in a
 * gateway, so the session keeps every capability. It is sent as its own field
 * rather than typed into the Command box because the backend has to apply the
 * prefix AFTER the adapter builds its managed argv; prefixing first makes the
 * adapter see a foreign argv[0] and silently drop its sandbox / permission /
 * reasoning flags.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

// The composable pulls adapter metadata over HTTP; the launcher rules under
// test are pure form logic, so stub the network out rather than fake a server.
vi.mock('./useEffectiveAgent', () => ({
  useEffectiveAgent: (explicit: { value: string | null }) => ({
    get value() { return explicit.value ?? 'claude' },
  }),
}))
vi.mock('./useBackend', () => ({
  useBackend: () => ({ value: null }),
}))

import { useCreateSessionForm } from './useCreateSessionForm'

describe('useCreateSessionForm — launcher', () => {
  beforeEach(() => { setActivePinia(createPinia()) })

  it('defaults to no launcher', () => {
    const form = useCreateSessionForm()
    expect(form.launcher.value).toBeNull()
  })

  it('omits the field entirely when unset', async () => {
    const form = useCreateSessionForm()
    form.cwd.value = '/tmp'
    const seen: any[] = []
    await form.submit(async (p) => { seen.push(p); return {} as any })
    // `undefined`, not `null`: the backend treats an absent launcher as
    // "native", and sending null would be a value it has to special-case.
    expect(seen[0].launcher).toBeUndefined()
  })

  it('sends the launcher id when chosen', async () => {
    const form = useCreateSessionForm()
    form.cwd.value = '/tmp'
    form.launcher.value = 'stepcode'
    const seen: any[] = []
    await form.submit(async (p) => { seen.push(p); return {} as any })
    expect(seen[0].launcher).toBe('stepcode')
  })

  it('clears the launcher when the agent changes', () => {
    // Launchers declare which agents they wrap. Carrying a stale one across an
    // agent switch would 400 at submit; clearing is quieter than explaining.
    const form = useCreateSessionForm()
    form.launcher.value = 'stepcode'
    form.setExplicitAgent('codex')
    expect(form.launcher.value).toBeNull()
  })

  it('keeps the launcher across an argv edit', () => {
    // Editing Command is not a change of gateway.
    const form = useCreateSessionForm()
    form.launcher.value = 'stepcode'
    form.markArgvDirty()
    expect(form.launcher.value).toBe('stepcode')
  })
})

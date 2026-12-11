/**
 * Pinia store for the agent-CLI catalogue.
 *
 * Loaded lazily and cached. The explicit Scan action refreshes both catalogue
 * detection and the runtime backend list, so a CLI installed while CSM is
 * open becomes selectable without restarting the backend.
 *
 * `enabled` governs whether a CLI is OFFERED in New Session, not whether it can
 * be spawned — the backend registry still honours an explicit request for a
 * disabled-but-installed CLI. Keeping those two separate means turning one off
 * declutters the picker without breaking a saved workflow that names it.
 */
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import {
  addSessionCli,
  deleteSessionCli,
  discoverSessionClis,
  listSessionClis,
  setSessionCliEnabled,
  type CustomCliPayload,
  type SessionCli,
} from '../api/sessionClis'
import { formatApiError } from '../api/client'
import { useBackendsStore } from './backends'

export const useSessionClisStore = defineStore('sessionClis', () => {
  const items = ref<SessionCli[]>([])
  const candidates = ref<string[]>([])
  const loading = ref(false)
  const loaded = ref(false)
  const scanning = ref(false)
  const error = ref<string | null>(null)

  async function refresh() {
    loading.value = true
    error.value = null
    try {
      items.value = await listSessionClis()
      loaded.value = true
    } catch (e) {
      error.value = formatApiError(e)
    } finally {
      loading.value = false
    }
  }

  async function ensureLoaded() {
    if (!loaded.value && !loading.value) await refresh()
  }

  /** Narrow scan of agent-CLI install dirs. On demand — it touches the disk. */
  async function scan() {
    scanning.value = true
    error.value = null
    try {
      const backends = useBackendsStore()
      const [found, known] = await Promise.all([
        discoverSessionClis(),
        listSessionClis(),
        backends.refresh(),
      ])
      candidates.value = found
      items.value = known
      loaded.value = true
    } catch (e) {
      error.value = formatApiError(e)
    } finally {
      scanning.value = false
    }
  }

  async function toggle(id: string, enabled: boolean) {
    await setSessionCliEnabled(id, enabled)
    const hit = items.value.find(i => i.id === id)
    if (hit) hit.enabled = enabled
  }

  async function addCustom(payload: CustomCliPayload) {
    const created = await addSessionCli(payload)
    items.value = [...items.value, created]
    candidates.value = candidates.value.filter(c => c !== payload.bin)
    return created
  }

  async function remove(id: string) {
    await deleteSessionCli(id)
    await refresh()
  }

  /** Installed + enabled externals — the ones New Session should offer. */
  const offerable = computed(() =>
    items.value.filter(i => i.kind === 'external' && i.installed && i.enabled),
  )

  /** Installed + enabled launchers, for the "run it through" control. */
  const launchers = computed(() =>
    items.value.filter(i => i.kind === 'launcher' && i.installed && i.enabled),
  )

  function launchersFor(agent: string | null) {
    if (!agent) return []
    return launchers.value.filter(l => l.wraps.length === 0 || l.wraps.includes(agent))
  }

  return {
    items, candidates, loading, loaded, scanning, error,
    refresh, ensureLoaded, scan, toggle, addCustom, remove,
    offerable, launchers, launchersFor,
  }
})

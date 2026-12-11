<!--
  Settings > Agent CLIs.

  Two lists, kept visibly apart because they are different promises:

    Core agents   — claude / codex, from /api/backends. The whole product is
                    built around these two: message stream, resume, chat,
                    usage, sync. Read-only here; they are not a preference.
    Session CLIs  — from /api/session-clis. Spawnable in a PTY and nothing
                    more. Shown INCLUDING the ones you have not installed,
                    because a list is the only thing that can tell you what
                    exists to go and get — detection, by definition, cannot.

  The `confidence` badge is not decoration. The catalogue was assembled from
  research on a landscape that turns over monthly, so some binary names are
  guesses; a wrong guess shows up as "not installed" and nothing worse. Saying
  so on the row is more honest than a list that looks authoritative.
-->
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useBackendsStore } from '../stores/backends'
import { useSessionClisStore } from '../stores/sessionClis'
import { formatApiError } from '../api/client'

const backends = useBackendsStore()
const clis = useSessionClisStore()

onMounted(() => {
  // Entering Settings is itself a rescan boundary. A CLI installed from an
  // external terminal should move into "Installed" without a page reload.
  backends.refresh()
  clis.refresh()
})

const coreAgents = computed(() =>
  backends.items.filter(b => b.status.capabilities.includes('transcript')),
)

const installed = computed(() => clis.items.filter(c => c.installed))
const notInstalled = computed(() => clis.items.filter(c => !c.installed))

const busy = ref<string | null>(null)
const rowError = ref<string | null>(null)

async function onToggle(id: string, enabled: boolean) {
  busy.value = id
  rowError.value = null
  try {
    await clis.toggle(id, enabled)
  } catch (e) {
    rowError.value = formatApiError(e)
  } finally {
    busy.value = null
  }
}

async function onRemove(id: string) {
  busy.value = id
  rowError.value = null
  try {
    await clis.remove(id)
  } catch (e) {
    rowError.value = formatApiError(e)
  } finally {
    busy.value = null
  }
}

// --- custom entry ---------------------------------------------------------
const showAdd = ref(false)
const draft = ref({ id: '', label: '', bin: '', kind: 'external' as 'external' | 'launcher' })
const addError = ref<string | null>(null)
const adding = ref(false)

function startAdd(prefillBin = '') {
  draft.value = { id: prefillBin, label: '', bin: prefillBin, kind: 'external' }
  addError.value = null
  showAdd.value = true
}

async function submitAdd() {
  adding.value = true
  addError.value = null
  try {
    await clis.addCustom({
      id: draft.value.id.trim(),
      label: draft.value.label.trim() || undefined,
      bin: draft.value.bin.trim(),
      kind: draft.value.kind,
    })
    showAdd.value = false
  } catch (e) {
    addError.value = formatApiError(e)
  } finally {
    adding.value = false
  }
}

const installHint = (c: { install: Record<string, string> }) =>
  Object.entries(c.install).map(([k, v]) => `${k}: ${v}`).join('  ·  ')
</script>

<template>
  <div class="acs">
    <section class="card">
      <h3 class="acs-h">Core agents</h3>
      <p class="acs-sub">
        Everything in CSM is built around these — message stream, resume, chat,
        token usage and config sync all key off them. Not configurable here.
      </p>
      <ul class="acs-list">
        <li v-for="b in coreAgents" :key="b.name" class="acs-row">
          <span class="acs-dot" :style="{ background: b.color }" />
          <span class="acs-name">{{ b.display_name }}</span>
          <code class="acs-bin">{{ b.name }}</code>
          <span class="acs-status" :class="b.status.usable ? 'ok' : 'bad'">
            {{ b.status.usable ? (b.status.version || 'ready') : (b.status.error || 'unavailable') }}
          </span>
        </li>
      </ul>
    </section>

    <section class="card">
      <header class="acs-head">
        <h3 class="acs-h">Session CLIs</h3>
        <div class="acs-head-actions">
          <button class="acs-btn" :disabled="clis.scanning" @click="clis.scan()">
            {{ clis.scanning ? 'Scanning…' : 'Scan for others' }}
          </button>
          <button class="acs-btn" @click="startAdd()">+ Add</button>
        </div>
      </header>
      <p class="acs-sub">
        These get a terminal and nothing else — no message stream, no resume, no
        usage. Turning one off hides it from New Session; it stays spawnable if
        something asks for it by name.
      </p>
      <p v-if="rowError" class="acs-err">{{ rowError }}</p>

      <ul class="acs-list" v-if="installed.length">
        <li v-for="c in installed" :key="c.id" class="acs-row">
          <input
            type="checkbox"
            :checked="c.enabled"
            :disabled="busy === c.id"
            @change="onToggle(c.id, ($event.target as HTMLInputElement).checked)"
          />
          <span class="acs-name">{{ c.label }}</span>
          <code class="acs-bin" :title="c.path || ''">{{ c.bins[0] }}</code>
          <span v-if="c.kind === 'launcher'" class="acs-tag launcher">
            wraps {{ c.wraps.join(' / ') || 'any' }}
          </span>
          <span v-if="c.user_defined" class="acs-tag">custom</span>
          <button v-if="c.user_defined" class="acs-link" :disabled="busy === c.id"
            @click="onRemove(c.id)">remove</button>
        </li>
      </ul>
      <p v-else class="acs-empty">None of the catalogued CLIs are installed here.</p>

      <details class="acs-more" v-if="notInstalled.length">
        <summary>{{ notInstalled.length }} not installed</summary>
        <ul class="acs-list">
          <li v-for="c in notInstalled" :key="c.id" class="acs-row dim">
            <span class="acs-name">{{ c.label }}</span>
            <code class="acs-bin">{{ c.bins[0] }}</code>
            <span class="acs-tag" :class="'conf-' + c.confidence">{{ c.confidence }}</span>
            <span class="acs-hint">{{ installHint(c) }}</span>
            <a v-if="c.homepage" class="acs-link" :href="c.homepage" target="_blank" rel="noopener">site</a>
          </li>
        </ul>
        <p class="acs-note">
          A <code>low</code> confidence row may simply never resolve — the binary
          name is a best guess from research, and the cost of being wrong is this
          line and nothing else.
        </p>
      </details>

      <div v-if="clis.candidates.length" class="acs-candidates">
        <h4 class="acs-h4">Found on this machine, not in the catalogue</h4>
        <p class="acs-sub">
          Executables in the directories agent CLIs install into. This cannot tell
          an agent from any other binary that lives there, so nothing is enabled
          for you — and turning one into a usable entry needs a label and a
          command, which only you have.
        </p>
        <ul class="acs-chips">
          <li v-for="name in clis.candidates" :key="name">
            <button class="acs-chip" @click="startAdd(name)">{{ name }}</button>
          </li>
        </ul>
      </div>
    </section>

    <div v-if="showAdd" class="acs-modal-back" @click.self="showAdd = false">
      <div class="acs-modal">
        <h4 class="acs-h4">Add a CLI</h4>
        <label class="acs-f"><span>Id</span>
          <input v-model="draft.id" placeholder="my-agent" /></label>
        <label class="acs-f"><span>Binary</span>
          <input v-model="draft.bin" placeholder="my-agent" /></label>
        <label class="acs-f"><span>Label</span>
          <input v-model="draft.label" placeholder="My Agent" /></label>
        <label class="acs-f"><span>Kind</span>
          <select v-model="draft.kind">
            <option value="external">Terminal only</option>
            <option value="launcher">Launcher (wraps an agent)</option>
          </select>
        </label>
        <p class="acs-note">The binary must be on PATH or in a supported user
          install directory now — a missing command would be an option that can
          only fail.</p>
        <p v-if="addError" class="acs-err">{{ addError }}</p>
        <div class="acs-modal-actions">
          <button class="acs-btn" @click="showAdd = false">Cancel</button>
          <button class="acs-btn primary" :disabled="adding || !draft.id.trim() || !draft.bin.trim()"
            @click="submitAdd">{{ adding ? 'Adding…' : 'Add' }}</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.acs { display: flex; flex-direction: column; gap: 16px; }
.acs-h { margin: 0 0 4px; font-size: 15px; }
.acs-h4 { margin: 0 0 6px; font-size: 13px; }
.acs-sub { margin: 0 0 12px; font-size: 12px; color: var(--ink-dim, #666); line-height: 1.5; }
.acs-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.acs-head-actions { display: flex; gap: 6px; flex-shrink: 0; }
.acs-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 2px; }
.acs-row { display: flex; align-items: center; gap: 8px; padding: 6px 4px; border-bottom: 1px solid var(--border); font-size: 13px; }
.acs-row.dim { opacity: 0.62; }
.acs-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
.acs-name { font-weight: 500; }
.acs-bin { font-family: ui-monospace, monospace; font-size: 11px; color: var(--ink-dim, #666); }
.acs-status { margin-left: auto; font-size: 11px; }
.acs-status.ok { color: var(--pastel-green-fg, #1b5e20); }
.acs-status.bad { color: var(--pastel-red-fg, #b3261e); }
.acs-tag { font-size: 10px; padding: 1px 6px; border-radius: 999px; background: var(--surface-2, #eee); color: var(--ink-dim, #666); }
.acs-tag.launcher { background: var(--pastel-blue-bg, #e3f2fd); color: var(--pastel-blue-fg, #0d47a1); }
.acs-tag.conf-low { background: var(--pastel-amber-bg, #fff8e1); color: var(--pastel-amber-fg, #8a6d00); }
.acs-hint { font-size: 11px; color: var(--ink-dim, #666); margin-left: auto; font-family: ui-monospace, monospace; }
.acs-empty { font-size: 12px; color: var(--ink-dim, #666); font-style: italic; }
.acs-more { margin-top: 10px; font-size: 12px; }
.acs-more summary { cursor: pointer; color: var(--ink-dim, #666); padding: 4px 0; }
.acs-note { font-size: 11px; color: var(--ink-dim, #666); line-height: 1.5; margin: 8px 0 0; }
.acs-err { font-size: 12px; color: var(--pastel-red-fg, #b3261e); margin: 6px 0; }
.acs-btn { padding: 5px 10px; border: 1px solid var(--border); border-radius: 6px; background: var(--canvas); color: var(--ink); font-size: 12px; font-family: inherit; cursor: pointer; }
.acs-btn:disabled { opacity: 0.6; cursor: not-allowed; }
.acs-btn.primary { background: var(--ink); color: var(--canvas); }
.acs-link { background: none; border: none; padding: 0; font-size: 11px; color: var(--link, #0d47a1); cursor: pointer; text-decoration: underline; }
.acs-candidates { margin-top: 16px; padding-top: 12px; border-top: 1px solid var(--border); }
.acs-chips { list-style: none; margin: 0; padding: 0; display: flex; flex-wrap: wrap; gap: 6px; }
.acs-chip { padding: 3px 9px; border: 1px dashed var(--border); border-radius: 999px; background: var(--canvas); color: var(--ink); font-size: 11px; font-family: ui-monospace, monospace; cursor: pointer; }
.acs-chip:hover { border-style: solid; }
.acs-modal-back { position: fixed; inset: 0; background: rgba(0,0,0,0.35); display: flex; align-items: center; justify-content: center; z-index: 50; }
.acs-modal { background: var(--canvas); border: 1px solid var(--border); border-radius: 10px; padding: 18px; width: min(420px, 92vw); display: flex; flex-direction: column; gap: 10px; }
.acs-f { display: flex; align-items: center; gap: 10px; font-size: 12px; }
.acs-f span { width: 70px; flex-shrink: 0; color: var(--ink-dim, #666); }
.acs-f input, .acs-f select { flex: 1; padding: 5px 8px; border: 1px solid var(--border); border-radius: 6px; background: var(--canvas); color: var(--ink); font-family: inherit; font-size: 12px; }
.acs-modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 4px; }
</style>

<script setup lang="ts">
/**
 * Cross-agent memory store — the Memory tab of Settings > Sync.
 *
 * This is NOT the `memory` resource type on the Sync tab. That one shares a
 * global instruction FILE (`~/.claude/CLAUDE.md`) as a marker block, and its
 * cost is per-turn: everything in it is resident in every prompt. This panel
 * manages CSM-owned facts that land in each agent's own long-term memory
 * store (claude's `projects/<slug>/memory/`, codex's `memories/MEMORY.md`),
 * where only a one-line hook is resident and the body is fetched on demand.
 * Two different cost models, which is why they are separate surfaces and why
 * the Sync tab's button is labelled "Instructions (md)".
 *
 * It lives here rather than on its own route because the thing you actually
 * want to see about a memory is whether each agent has it yet — that is a
 * sync question, answered by the same sentinel vocabulary as the rest of
 * this panel.
 */
import { apiErrorMessage } from '../lib/apiError'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  memoryApi,
  type MemoryAutoState,
  type MemoryCandidate,
  type MemoryKind,
  type MemoryRow,
} from '../api/memory'
import { listBackends, type Backend } from '../api/backends'

// `active` is the tab's visibility. The panel is kept mounted once opened
// (so a half-typed memory survives a tab flick) but its data must not be:
// the cadence pill is read off sync config that the Sync tab next door can
// change, so coming back to a stale "every 24h" after switching Auto-sync
// off would be the panel contradicting the switch that governs it.
const props = withDefaults(defineProps<{ active?: boolean }>(), { active: true })

const items = ref<MemoryRow[]>([])
const auto = ref<MemoryAutoState | null>(null)
const agents = ref<Backend[]>([])
const loading = ref(false)
const loadErr = ref('')
const notice = ref('')
const showArchived = ref(false)

// --- editor -----------------------------------------------------------
// Modal-scoped errors. `loadErr` renders at the top of the panel, which a
// fixed full-screen overlay covers completely — a failed Save used to look
// like a dead button.
const formErr = ref('')
const saveBusy = ref(false)
const syncBusy = ref(false)
const editing = ref<MemoryRow | null>(null)
const draft = ref({
  title: '',
  summary: '',
  body: '',
  kind: 'project' as MemoryKind,
  project_cwd: '',
  share_scope: [] as string[],
})
const editorOpen = ref(false)

// --- ingest -----------------------------------------------------------
const ingestOpen = ref(false)
const ingestAgent = ref('claude')
const ingestCwd = ref('')
const candidates = ref<MemoryCandidate[]>([])
const picked = ref<Set<string>>(new Set())
const ingestBusy = ref(false)
const ingestRan = ref(false)
const ingestErr = ref('')

// Mirrors `VALID_KINDS` in modules/memory/store.py. The gloss is what the
// kind is FOR, not a translation — picking the wrong kind is the difference
// between a fact that survives the project and one that shouldn't.
const KIND_LABEL: Record<MemoryKind, string> = {
  feedback: 'how I should work',
  project: 'this project',
  user: 'who you are',
  reference: 'external pointer',
}

/** Group by project so a repo's facts read together. */
const grouped = computed(() => {
  const by = new Map<string, MemoryRow[]>()
  for (const r of items.value) {
    const k = r.project_cwd || '(global)'
    if (!by.has(k)) by.set(k, [])
    by.get(k)!.push(r)
  }
  return [...by.entries()].sort((a, b) => a[0].localeCompare(b[0]))
})

// Epoch guard: `showArchived` is a checkbox, so two toggles in a second are
// two in-flight GETs with different filters, and the slower one wins on
// arrival — leaving the list showing the opposite of the checkbox. Same
// stale-response class the mobile session store was fixed for on
// 2026-09-02; here the results aren't keyed, so the late one is dropped.
let epoch = 0

async function refresh() {
  const mine = ++epoch
  loading.value = true
  loadErr.value = ''
  try {
    const [m, b] = await Promise.all([
      memoryApi.list({ include_archived: showArchived.value }),
      // A failed adapter probe must not blank the memory list — the agent
      // picker degrades to empty, the facts still render.
      listBackends().catch(() => [] as Backend[]),
    ])
    if (mine !== epoch) return
    items.value = m.items
    auto.value = m.auto ?? null
    agents.value = b
  } catch (e) {
    if (mine !== epoch) return
    loadErr.value = apiErrorMessage(e)
  } finally {
    if (mine === epoch) loading.value = false
  }
}

function openNew() {
  editing.value = null
  formErr.value = ''
  draft.value = {
    title: '', summary: '', body: '', kind: 'project',
    project_cwd: '', share_scope: [],
  }
  editorOpen.value = true
}

function openEdit(r: MemoryRow) {
  editing.value = r
  formErr.value = ''
  draft.value = {
    title: r.title,
    summary: r.summary,
    body: r.body,
    kind: r.kind,
    project_cwd: r.project_cwd || '',
    share_scope: [...r.share_scope],
  }
  editorOpen.value = true
}

async function save() {
  if (saveBusy.value) return  // create is a non-idempotent POST
  formErr.value = ''
  const payload = {
    title: draft.value.title.trim(),
    summary: draft.value.summary.trim(),
    body: draft.value.body.trim(),
    kind: draft.value.kind,
    project_cwd: draft.value.project_cwd.trim() || null,
    share_scope: draft.value.share_scope,
  }
  if (!payload.title || !payload.summary || !payload.body) {
    formErr.value = 'title / summary / body are all required'
    return
  }
  saveBusy.value = true
  try {
    if (editing.value) await memoryApi.patch(editing.value.id, payload)
    else await memoryApi.create(payload)
    editorOpen.value = false
    await refresh()
  } catch (e) {
    formErr.value = apiErrorMessage(e)
  } finally {
    saveBusy.value = false
  }
}

async function archive(r: MemoryRow) {
  // Archive is reversible-ish (the row survives) but the fanout will
  // strip the copies from every agent, so it still deserves a confirm.
  if (!confirm(`Archive "${r.title}"? The next sync removes it from every agent.`)) return
  try {
    await memoryApi.archive(r.id)
    await refresh()
  } catch (e) {
    loadErr.value = apiErrorMessage(e)
  }
}

function toggleScope(agent: string) {
  const i = draft.value.share_scope.indexOf(agent)
  if (i >= 0) draft.value.share_scope.splice(i, 1)
  else draft.value.share_scope.push(agent)
}

async function syncNow() {
  if (syncBusy.value) return
  notice.value = ''
  loadErr.value = ''
  syncBusy.value = true
  try {
    const r = await memoryApi.sync()
    notice.value = r.results
      .map(x => `${x.agent}: ${x.status}${x.detail ? ` (${x.detail})` : ''}`)
      .join(' · ')
    await refresh()
  } catch (e) {
    loadErr.value = apiErrorMessage(e)
  } finally {
    syncBusy.value = false
  }
}

/** Reset on close: the picked refs belong to the directory they were read
 *  from. Reopening against a different repo and submitting the leftovers
 *  would POST repo A's origin_refs with repo B's project_cwd. */
function closeIngest() {
  ingestOpen.value = false
  candidates.value = []
  picked.value = new Set()
  ingestRan.value = false
  ingestErr.value = ''
}

async function loadCandidates() {
  if (!ingestCwd.value.trim()) {
    ingestErr.value = 'ingest needs a project directory'
    return
  }
  ingestBusy.value = true
  ingestErr.value = ''
  try {
    const r = await memoryApi.ingest(ingestAgent.value, ingestCwd.value.trim())
    candidates.value = r.candidates
    picked.value = new Set(
      r.candidates.filter(c => !c.already_imported && c.origin_ref).map(c => c.origin_ref!),
    )
    ingestRan.value = true
  } catch (e) {
    ingestErr.value = apiErrorMessage(e)
  } finally {
    ingestBusy.value = false
  }
}

function togglePick(ref_: string | null) {
  if (!ref_) return
  const s = new Set(picked.value)
  if (s.has(ref_)) s.delete(ref_)
  else s.add(ref_)
  picked.value = s
}

async function confirmIngest() {
  if (!picked.value.size) return
  ingestBusy.value = true
  try {
    const r = await memoryApi.ingestConfirm({
      agent: ingestAgent.value,
      project_cwd: ingestCwd.value.trim(),
      origin_refs: [...picked.value],
      share_scope: [],
    })
    notice.value = `ingested ${r.created.length}`
    closeIngest()
    await refresh()
  } catch (e) {
    ingestErr.value = apiErrorMessage(e)
  } finally {
    ingestBusy.value = false
  }
}

/**
 * How long a `pending` chip will actually stay pending. Delivery rides the
 * shared sync cadence (2026-09-23), which the user sets in hours — so this
 * can legitimately read "every 24 hours", and a chip with no explanation of
 * that reads as a stuck sync rather than a scheduled one.
 */
const cadenceLabel = computed(() => {
  const a = auto.value
  if (!a) return ''
  if (!a.enabled) return 'Scheduled delivery is off for this module'
  if (!a.scheduled) return 'Auto-sync is off — delivery only happens on Sync now'
  const m = a.interval_minutes
  const every = m % 60 === 0 ? `${m / 60}h` : `${m}m`
  return `Delivered on the shared sync tick, every ${every}`
})

function stateLabel(v: string): string {
  if (v === 'synced') return 'synced'
  if (v === 'UNSUPPORTED') return 'unsupported'
  if (v === 'UNKNOWN') return 'retry'
  if (v.startsWith('DIVERGED:')) return 'diverged'
  return 'pending'
}

function onKey(e: KeyboardEvent) {
  if (e.key !== 'Escape') return
  // Innermost first: ingest can't be open under the editor, but ordering
  // this way keeps it correct if that ever changes.
  if (ingestOpen.value) closeIngest()
  else if (editorOpen.value) editorOpen.value = false
}

onMounted(() => {
  refresh()
  window.addEventListener('keydown', onKey)
})
onBeforeUnmount(() => window.removeEventListener('keydown', onKey))

// The panel stays mounted across tab switches (see `active` above), so
// re-entering it is the only moment its data can go stale.
watch(() => props.active, (now, before) => { if (now && !before) refresh() })
</script>

<template>
  <div class="memory-panel">
    <p class="hint">
      Facts CSM owns, delivered into each agent's <strong>own</strong> long-term
      memory store — claude's <code>projects/&lt;slug&gt;/memory/</code>, codex's
      <code>memories/MEMORY.md</code>. Retrieved on demand, so only the one-line
      summary is resident in context. This is a different mechanism from
      <em>Instructions (md)</em> on the Sync tab, which shares a file that is
      resident in full on every turn.
    </p>

    <div class="mem-bar">
      <span class="pill">{{ items.length }} {{ items.length === 1 ? 'entry' : 'entries' }}</span>
      <span v-if="cadenceLabel" class="pill" :class="auto?.scheduled ? 'ok' : 'warn'">
        {{ cadenceLabel }}
      </span>
      <label class="chk">
        <input type="checkbox" v-model="showArchived" @change="refresh" /> show archived
      </label>
      <span class="grow"></span>
      <button class="sm" @click="ingestOpen = true">Ingest from agent…</button>
      <button class="sm" @click="syncNow">Sync now</button>
      <button class="primary sm" @click="openNew">+ New memory</button>
      <button class="sm" @click="refresh" :disabled="loading">{{ loading ? '…' : '↻' }}</button>
    </div>

    <div v-if="loadErr" class="banner err">{{ loadErr }}</div>
    <div v-if="notice" class="banner ok">{{ notice }}</div>

    <div v-if="!loading && !loadErr && !items.length" class="empty">
      No memories yet. Write one, or ingest what claude already recorded.
    </div>

    <div v-for="[project, rows] in grouped" :key="project" class="group">
      <h4 class="project mono">{{ project }}</h4>
      <div
        v-for="r in rows"
        :key="r.id"
        class="item"
        :class="{ archived: !!r.archived_at }"
      >
        <div class="item-head">
          <span class="kind" :title="KIND_LABEL[r.kind]">{{ r.kind }}</span>
          <strong class="title">{{ r.title }}</strong>
          <code class="key mono">{{ r.key }}</code>
          <span class="grow"></span>
          <span v-if="r.origin !== 'manual'" class="origin">from {{ r.origin }}</span>
          <span v-if="r.archived_at" class="origin">archived</span>
        </div>
        <div class="summary">{{ r.summary }}</div>
        <div class="scope">
          <span v-if="!r.share_scope.length" class="none">not shared with any agent</span>
          <span
            v-for="a in r.share_scope"
            :key="a"
            class="pill"
            :class="r.sync_state[a] === 'synced' ? 'ok' : 'warn'"
          >{{ a }} · {{ stateLabel(r.sync_state[a] || '') }}</span>
        </div>
        <div class="actions">
          <button class="sm" @click="openEdit(r)">Edit</button>
          <button v-if="!r.archived_at" class="sm danger" @click="archive(r)">Archive</button>
        </div>
      </div>
    </div>

    <!-- editor -->
    <div v-if="editorOpen" class="modal-back" @click.self="editorOpen = false">
      <div class="modal">
        <h3>{{ editing ? 'Edit memory' : 'New memory' }}</h3>
        <label>Title<input v-model="draft.title" placeholder="one line naming the fact" /></label>
        <label>
          Summary — the only part resident in context
          <input v-model="draft.summary" placeholder="the hook that makes the agent open the body" />
        </label>
        <label>Body<textarea v-model="draft.body" rows="8" placeholder="the fact, why it's true, how to apply it"></textarea></label>
        <label>
          Kind
          <select v-model="draft.kind">
            <option v-for="(l, k) in KIND_LABEL" :key="k" :value="k">{{ k }} · {{ l }}</option>
          </select>
        </label>
        <label>Project directory (blank = global)<input v-model="draft.project_cwd" placeholder="/path/to/project" /></label>
        <div class="scope-pick">
          <span>Deliver to:</span>
          <label v-for="a in agents" :key="a.name" class="chk">
            <input
              type="checkbox"
              :checked="draft.share_scope.includes(a.name)"
              @change="toggleScope(a.name)"
            /> {{ a.name }}
          </label>
          <span v-if="!agents.length" class="hint tiny">no agents detected</span>
        </div>
        <div v-if="formErr" class="banner err">{{ formErr }}</div>
        <div class="modal-actions">
          <button class="sm" @click="editorOpen = false">Cancel</button>
          <button class="primary sm" :disabled="saveBusy" @click="save">
            {{ saveBusy ? 'Saving…' : 'Save' }}
          </button>
        </div>
      </div>
    </div>

    <!-- ingest -->
    <div v-if="ingestOpen" class="modal-back" @click.self="closeIngest">
      <div class="modal wide">
        <h3>Ingest memories from an agent</h3>
        <p class="hint">
          Reads only what that agent wrote itself — anything CSM pushed is
          filtered out at the adapter, so it can't loop back. Reading writes
          nothing; only what you tick is stored.
        </p>
        <div class="row">
          <label>
            Agent
            <select v-model="ingestAgent">
              <option v-for="a in agents" :key="a.name" :value="a.name">{{ a.name }}</option>
            </select>
          </label>
          <label class="grow-input">
            Project directory
            <input v-model="ingestCwd" placeholder="/path/to/project" />
          </label>
          <button class="sm" @click="loadCandidates" :disabled="ingestBusy">Read</button>
        </div>

        <div v-if="candidates.length" class="cands">
          <label v-for="(c, i) in candidates" :key="c.origin_ref || `k${i}:${c.proposed_key}`" class="cand">
            <!-- A candidate with no origin_ref can't be selected: confirm
                 addresses entries BY ref, so a tickable box would look
                 chosen and then silently not be submitted. -->
            <input
              type="checkbox"
              :disabled="c.already_imported || !c.origin_ref"
              :checked="!!c.origin_ref && picked.has(c.origin_ref)"
              @change="togglePick(c.origin_ref)"
            />
            <span class="cand-body">
              <strong>{{ c.title }}</strong>
              <code class="mono">{{ c.proposed_key }}</code>
              <em v-if="c.already_imported">already ingested ({{ c.existing_key }})</em>
              <em v-else-if="!c.origin_ref">no source file — can't be ingested</em>
              <span class="cand-sum">{{ c.summary }}</span>
            </span>
          </label>
        </div>
        <div v-else-if="ingestRan && !ingestBusy" class="empty small">
          Nothing to ingest from {{ ingestAgent }}.
        </div>

        <div v-if="ingestErr" class="banner err">{{ ingestErr }}</div>
        <div class="modal-actions">
          <button class="sm" @click="closeIngest">Close</button>
          <button class="primary sm" :disabled="!picked.size || ingestBusy" @click="confirmIngest">
            Ingest {{ picked.size }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.memory-panel { display: block; }
.grow { flex: 1; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.hint { color: var(--muted, #888); font-size: .85rem; margin: 0 0 .8rem; line-height: 1.5; }
.hint.tiny { font-size: .75rem; }
.mem-bar { display: flex; align-items: center; gap: .5rem; flex-wrap: wrap; margin-bottom: .7rem; }
.banner { padding: .35rem .6rem; border-radius: 4px; font-size: .82rem; margin: .4rem 0; }
.banner.err { color: #c0392b; background: rgba(192, 57, 43, .08); }
.banner.ok { color: #1e7e34; background: rgba(30, 126, 52, .08); }
.empty { color: var(--muted, #888); padding: 1.6rem 0; text-align: center; font-size: .85rem; }
.empty.small { padding: .8rem 0; }
.group { margin-top: 1rem; }
.project { font-size: .75rem; color: var(--muted, #888); margin: 0 0 .35rem; font-weight: 500; }
.item { border: 1px solid var(--border, #ddd); border-radius: 6px; padding: .55rem .7rem; margin-bottom: .45rem; }
.item.archived { opacity: .55; }
.item-head { display: flex; align-items: baseline; gap: .45rem; flex-wrap: wrap; }
.kind { font-size: .68rem; padding: .05rem .3rem; border: 1px solid var(--border, #ddd); border-radius: 3px; color: var(--muted, #888); }
.key { font-size: .7rem; color: var(--muted, #999); }
.origin { font-size: .7rem; color: var(--muted, #999); }
.summary { margin: .3rem 0; font-size: .86rem; }
.scope { display: flex; gap: .3rem; flex-wrap: wrap; margin: .25rem 0; }
.pill { font-size: .68rem; padding: .05rem .4rem; border-radius: 10px; border: 1px solid var(--border, #ddd); color: var(--muted, #888); }
.pill.ok { border-color: #2e7d32; color: #2e7d32; }
.pill.warn { border-color: #b26a00; color: #b26a00; }
.none { font-size: .7rem; color: var(--muted, #999); }
.actions { display: flex; gap: .35rem; margin-top: .25rem; }
button.sm { font-size: .75rem; padding: .15rem .45rem; }
.danger { color: #c0392b; }
.chk { font-size: .76rem; display: inline-flex; align-items: center; gap: .25rem; }

.modal-back { position: fixed; inset: 0; background: rgba(0,0,0,.35); display: flex; align-items: center; justify-content: center; z-index: 50; }
.modal { background: var(--bg, #fff); border-radius: 8px; padding: 1.1rem 1.25rem; width: min(560px, 92vw); max-height: 88vh; overflow: auto; }
.modal.wide { width: min(760px, 94vw); }
.modal h3 { margin: 0 0 .7rem; }
.modal label { display: block; margin-bottom: .55rem; font-size: .78rem; color: var(--muted, #777); }
.modal input, .modal textarea, .modal select { width: 100%; margin-top: .2rem; padding: .3rem .4rem; font: inherit; font-size: .85rem; }
.scope-pick { display: flex; gap: .6rem; flex-wrap: wrap; align-items: center; margin: .5rem 0; font-size: .78rem; }
.scope-pick input { width: auto; margin: 0; }
.modal-actions { display: flex; justify-content: flex-end; gap: .5rem; margin-top: .8rem; }
.row { display: flex; gap: .6rem; align-items: flex-end; }
.grow-input { flex: 1; }
.cands { max-height: 44vh; overflow: auto; border: 1px solid var(--border, #ddd); border-radius: 6px; padding: .4rem; }
.cand { display: flex; gap: .5rem; align-items: flex-start; padding: .35rem .2rem; border-bottom: 1px solid var(--border, #eee); }
.cand:last-child { border-bottom: none; }
.cand input { width: auto; margin-top: .2rem; }
.cand-body { display: flex; flex-direction: column; gap: .1rem; font-size: .8rem; }
.cand-sum { color: var(--muted, #888); font-size: .74rem; }
.cand em { color: #b26a00; font-size: .7rem; font-style: normal; }
</style>

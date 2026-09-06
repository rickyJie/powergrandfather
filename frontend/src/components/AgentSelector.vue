<!--
  Dropdown for picking a CLI adapter (used by the "New session" dialog and
  Settings page). Filters to `status.usable` by default so unusable
  adapters don't appear as valid choices.

  Grouped into full agents and terminal-only CLIs, because those are not the
  same offer and the difference is invisible once you've picked. A full agent
  gives you the message stream, resume and usage; a terminal-only CLI gives you
  a PTY and nothing else. The group heading says so at the moment of choosing
  rather than leaving it to be discovered afterwards, when an empty message
  stream reads as a bug.

  The split is derived from the backend-declared `transcript` capability, not
  from a name list, so a newly catalogued CLI lands in the right group without
  touching this file.

  Emits `update:modelValue` with the selected adapter name.
-->
<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { useBackendsStore } from '../stores/backends'
import { useSessionClisStore } from '../stores/sessionClis'

const props = withDefaults(defineProps<{
  modelValue: string | null
  usableOnly?: boolean
  allowNull?: boolean            // when true, includes "(use default)" option
  nullLabel?: string
}>(), {
  usableOnly: true,
  allowNull: false,
  nullLabel: '(use default)',
})

const emit = defineEmits<{ (e: 'update:modelValue', v: string | null): void }>()

const store = useBackendsStore()
const clis = useSessionClisStore()
onMounted(() => { store.ensureLoaded(); clis.ensureLoaded() })

// M9.2: `usable` is now a Pinia getter (computed), so reactive updates
// propagate cleanly and we don't allocate a new array per render.
const options = computed(() =>
  props.usableOnly ? store.usable : store.items,
)

const hasTranscript = (b: { status: { capabilities: string[] } }) =>
  b.status.capabilities.includes('transcript')

const fullAgents = computed(() => options.value.filter(hasTranscript))

// Terminal-only options, minus any the user has switched off in Settings.
// A CLI absent from the catalogue entirely (the gemini mock) is still shown:
// "no opinion recorded" is not "hidden".
const terminalOnly = computed(() => {
  const disabled = new Set(
    clis.items.filter(c => !c.enabled).map(c => c.id),
  )
  return options.value.filter(b => !hasTranscript(b) && !disabled.has(b.name))
})

const isEmpty = computed(() => fullAgents.value.length + terminalOnly.value.length === 0)

function onChange(e: Event) {
  const v = (e.target as HTMLSelectElement).value
  emit('update:modelValue', v === '' ? null : v)
}
</script>

<template>
  <span class="agent-selector-wrap">
    <select
      class="agent-selector"
      :value="modelValue ?? ''"
      @change="onChange"
      :disabled="store.loading && !store.loaded"
    >
      <option v-if="allowNull" value="">{{ nullLabel }}</option>
      <optgroup v-if="fullAgents.length" label="Agents — full session">
        <option
          v-for="opt in fullAgents"
          :key="opt.name"
          :value="opt.name"
        >{{ opt.display_name }} ({{ opt.name }})</option>
      </optgroup>
      <optgroup v-if="terminalOnly.length" label="Terminal only — no message stream / resume">
        <option
          v-for="opt in terminalOnly"
          :key="opt.name"
          :value="opt.name"
        >{{ opt.display_name }} ({{ opt.name }})</option>
      </optgroup>
      <option
        v-if="isEmpty"
        value=""
        disabled
      >{{ store.loading ? '— loading… —' : store.error ? '— failed to load —' : '— no agents available —' }}</option>
    </select>
    <!-- A transient load failure leaves the list empty; give the user an
         immediate way to retry instead of a dead "no agents available". -->
    <button
      v-if="store.error && isEmpty"
      type="button"
      class="agent-retry"
      :disabled="store.loading"
      :title="store.error"
      @click="store.refresh()"
    >{{ store.loading ? '…' : '⟳ Retry' }}</button>
  </span>
</template>

<style scoped>
.agent-selector {
  padding: 6px 10px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--canvas);
  color: var(--ink);
  font-size: 13px;
  font-family: inherit;
}
.agent-selector:disabled { opacity: 0.6; cursor: not-allowed; }
.agent-selector-wrap { display: inline-flex; align-items: center; gap: 6px; }
.agent-retry {
  padding: 5px 9px;
  border: 1px solid var(--pastel-red-fg, #b3261e);
  border-radius: 6px;
  background: var(--canvas);
  color: var(--pastel-red-fg, #b3261e);
  font-size: 12px; font-family: inherit; cursor: pointer;
}
.agent-retry:hover:not(:disabled) { background: var(--pastel-red-bg, #fbe9e7); }
.agent-retry:disabled { opacity: 0.6; cursor: not-allowed; }
</style>

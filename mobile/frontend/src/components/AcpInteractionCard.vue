<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import type { AcpInteraction } from '../lib/acpConversation'

const props = defineProps<{ interaction: AcpInteraction; busy?: boolean }>()
const emit = defineEmits<{ (e: 'answer', response: Record<string, unknown>): void }>()

const obj = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : {}
const payload = computed(() => props.interaction.payload)
const options = computed(() => Array.isArray(payload.value.options)
  ? payload.value.options.map(obj) : [])
const questions = computed(() => Array.isArray(payload.value.questions)
  ? payload.value.questions.map(obj) : [])
const choices = reactive<Record<string, string[]>>({})
const formText = ref('{}')
const formError = ref('')

function choose(question: Record<string, unknown>, optionId: string) {
  const id = String(question.id ?? '')
  if (!id) return
  const existing = choices[id] ?? []
  if (question.allowMultiple) {
    choices[id] = existing.includes(optionId)
      ? existing.filter(value => value !== optionId) : [...existing, optionId]
  } else {
    choices[id] = [optionId]
  }
}

function answerQuestions() {
  emit('answer', { outcome: { outcome: 'answered', answers: questions.value.map(question => ({
    questionId: String(question.id ?? ''),
    selectedOptionIds: choices[String(question.id ?? '')] ?? [],
  })) } })
}

function acceptForm() {
  try {
    const parsed: unknown = JSON.parse(formText.value)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      throw new Error('Form data must be a JSON object')
    }
    formError.value = ''
    emit('answer', { action: 'accept', content: parsed as Record<string, unknown> })
  } catch (error) {
    formError.value = error instanceof Error ? error.message : 'Invalid JSON'
  }
}

function questionOptions(question: Record<string, unknown>): Record<string, unknown>[] {
  return Array.isArray(question.options) ? question.options.map(obj) : []
}

const detail = computed(() => JSON.stringify(payload.value, null, 2).slice(0, 4000))
</script>

<template>
  <section class="acp-interaction" :aria-label="interaction.kind">
    <div class="interaction-title">
      {{ interaction.kind === 'session/request_permission' ? 'Permission requested'
        : interaction.kind === 'cursor/create_plan' ? 'Review plan'
        : interaction.kind === 'cursor/ask_question' ? 'Agent question'
        : 'Agent form' }}
    </div>
    <p v-if="interaction.kind === 'session/request_permission'">
      {{ String(obj(payload.toolCall).title ?? payload.title ?? 'The agent requests permission.') }}
    </p>
    <template v-if="interaction.kind === 'session/request_permission'">
      <div class="interaction-actions">
        <button v-for="option in options" :key="String(option.optionId)" type="button"
          :disabled="busy" @click="emit('answer', { outcome: { outcome: 'selected', optionId: option.optionId } })">
          {{ String(option.name ?? option.kind ?? option.optionId) }}
        </button>
        <button type="button" :disabled="busy"
          @click="emit('answer', { outcome: { outcome: 'cancelled' } })">Cancel</button>
      </div>
    </template>
    <template v-else-if="interaction.kind === 'cursor/create_plan'">
      <details><summary>Plan details</summary><pre>{{ detail }}</pre></details>
      <div class="interaction-actions">
        <button type="button" :disabled="busy"
          @click="emit('answer', { outcome: { outcome: 'accepted' } })">Accept plan</button>
        <button type="button" :disabled="busy"
          @click="emit('answer', { outcome: { outcome: 'rejected' } })">Reject</button>
      </div>
    </template>
    <template v-else-if="interaction.kind === 'cursor/ask_question'">
      <div v-for="question in questions" :key="String(question.id)" class="question">
        <p>{{ String(question.question ?? question.title ?? question.id) }}</p>
        <label v-for="option in questionOptions(question)" :key="String(option.id)">
          <input :type="question.allowMultiple ? 'checkbox' : 'radio'"
            :name="`${interaction.id}-${String(question.id)}`"
            :checked="(choices[String(question.id)] ?? []).includes(String(option.id))"
            :disabled="busy" @change="choose(question, String(option.id))" />
          {{ String(option.label ?? option.text ?? option.id) }}
        </label>
      </div>
      <div class="interaction-actions">
        <button type="button" :disabled="busy" @click="answerQuestions">Submit answers</button>
        <button type="button" :disabled="busy"
          @click="emit('answer', { outcome: { outcome: 'skipped' } })">Skip</button>
      </div>
    </template>
    <template v-else-if="interaction.kind === 'elicitation/create'">
      <p>{{ String(payload.message ?? 'Enter the requested fields as JSON.') }}</p>
      <details><summary>Requested schema</summary><pre>{{ JSON.stringify(payload.requestedSchema ?? {}, null, 2) }}</pre></details>
      <textarea v-model="formText" rows="4" aria-label="Form data as JSON" spellcheck="false" />
      <p v-if="formError" class="interaction-error">{{ formError }}</p>
      <div class="interaction-actions">
        <button type="button" :disabled="busy" @click="acceptForm">Submit</button>
        <button type="button" :disabled="busy" @click="emit('answer', { action: 'decline' })">Decline</button>
      </div>
    </template>
  </section>
</template>

<style scoped>
.acp-interaction { border: 1px solid var(--border, #ddd); border-radius: 10px; padding: 12px; background: var(--card, #fff); }
.interaction-title { font-weight: 650; }
.acp-interaction p { margin: 8px 0; white-space: pre-wrap; }
.interaction-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.interaction-actions button { border: 1px solid var(--border, #bbb); border-radius: 7px; background: var(--canvas, #f7f7f7); color: var(--ink, #222); padding: 7px 10px; cursor: pointer; }
.interaction-actions button:disabled { opacity: .55; cursor: wait; }
.question { margin: 10px 0; }
.question label { display: block; padding: 4px 0; }
textarea { width: 100%; box-sizing: border-box; font: 12px monospace; margin-top: 8px; border: 1px solid var(--border, #bbb); border-radius: 6px; padding: 8px; }
pre { overflow: auto; max-height: 200px; font-size: 11px; }
.interaction-error { color: var(--pastel-red-fg, #b3261e); }
</style>

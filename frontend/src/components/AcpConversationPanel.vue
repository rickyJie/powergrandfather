<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { acpApi, newAcpMessageId } from '../api/acp'
import { formatApiError } from '../api/client'
import { applyAcpChanges, latestAcpTurnUsage, mergeOlderAcpPage, newAcpState, seedAcpState,
  type AcpChange, type AcpInteraction, type AcpItem } from '../lib/acpConversation'
import AcpInteractionCard from './AcpInteractionCard.vue'
import ChatMessage from './ChatMessage.vue'

const props = defineProps<{
  sid: string
  status: string
  features: string[]
}>()

const state = reactive(newAcpState())
const loading = ref(true)
const loadingOlder = ref(false)
const error = ref<string | null>(null)
const connected = ref(false)
const draft = ref('')
const sending = ref(false)
const sendError = ref<string | null>(null)
const answering = ref<string | null>(null)
const interactionError = ref<string | null>(null)
const cancelling = ref(false)
const scrollRef = ref<HTMLElement | null>(null)
let suppressAutoScroll = false
let pendingSend: { id: string; text: string } | null = null
let socket: WebSocket | null = null
let reconnectTimer: number | null = null
let pingTimer: number | null = null
let generation = 0
let retryCount = 0

const items = computed(() => [...state.items.values()].sort((a, b) => a.ordinal - b.ordinal))
const pending = computed(() => [...state.interactions.values()]
  .filter(value => value.state === 'pending'))
const latestUsage = computed(() => latestAcpTurnUsage(state))
const live = computed(() => ['starting', 'running', 'idle', 'waiting_input', 'waiting_auth']
  .includes(props.status))
const busy = computed(() => ['starting', 'running', 'waiting_auth'].includes(props.status))

watch(items, async () => {
  const element = scrollRef.value
  if (!element || suppressAutoScroll) return
  const nearBottom = element.scrollHeight - element.scrollTop - element.clientHeight < 100
  await nextTick()
  if (nearBottom) element.scrollTop = element.scrollHeight
})

function textOf(item: AcpItem): string {
  return typeof item.content.text === 'string' ? item.content.text : ''
}

function titleOf(item: AcpItem): string {
  if (item.kind === 'tool') return String(item.content.title ?? 'Tool call')
  if (item.kind === 'plan') return 'Plan'
  if (item.kind === 'thought') return 'Thought'
  return item.kind
}

function detailOf(item: AcpItem): string {
  return JSON.stringify(item.content, null, 2).slice(0, 8000)
}

function usageValue(value: unknown): string {
  return typeof value === 'number' && Number.isFinite(value) ? value.toLocaleString() : '未提供'
}

function clearConnection() {
  if (reconnectTimer !== null) clearTimeout(reconnectTimer)
  if (pingTimer !== null) clearInterval(pingTimer)
  reconnectTimer = null
  pingTimer = null
  if (socket) {
    socket.onclose = null
    socket.close()
    socket = null
  }
  connected.value = false
}

function connect(epoch: number) {
  if (epoch !== generation) return
  const ws = new WebSocket(acpApi.streamUrl(props.sid, state.streamSeq))
  socket = ws
  ws.onopen = () => {
    if (epoch !== generation) return
    connected.value = true
    retryCount = 0
    pingTimer = window.setInterval(() => {
      if (ws.readyState === WebSocket.OPEN) ws.send('ping')
    }, 25_000)
  }
  ws.onmessage = event => {
    if (epoch !== generation) return
    let frame: { type?: string; changes?: AcpChange[] }
    try { frame = JSON.parse(event.data) } catch { return }
    if (frame.type === 'changes' && Array.isArray(frame.changes)) {
      if (!applyAcpChanges(state, frame.changes)) void openConversation()
    }
  }
  ws.onclose = event => {
    if (pingTimer !== null) clearInterval(pingTimer)
    pingTimer = null
    connected.value = false
    if (epoch !== generation || [4400, 4401, 4404].includes(event.code)) return
    retryCount += 1
    const delay = Math.min(1000 * 2 ** Math.min(retryCount - 1, 5), 30_000)
    reconnectTimer = window.setTimeout(() => connect(epoch), delay)
  }
}

async function openConversation() {
  const epoch = ++generation
  clearConnection()
  loading.value = true
  error.value = null
  try {
    const snapshot = await acpApi.snapshot(props.sid)
    if (epoch !== generation) return
    seedAcpState(state, snapshot)
    loading.value = false
    connect(epoch)
  } catch (caught) {
    if (epoch !== generation) return
    error.value = formatApiError(caught)
    loading.value = false
  }
}

async function loadOlder() {
  if (!state.nextBeforeOrdinal || loadingOlder.value) return
  loadingOlder.value = true
  try {
    const page = await acpApi.snapshot(props.sid, state.nextBeforeOrdinal)
    const element = scrollRef.value
    const height = element?.scrollHeight ?? 0
    const top = element?.scrollTop ?? 0
    suppressAutoScroll = true
    mergeOlderAcpPage(state, page)
    await nextTick()
    if (element) element.scrollTop = top + element.scrollHeight - height
  } catch (caught) {
    error.value = formatApiError(caught)
  } finally {
    suppressAutoScroll = false
    loadingOlder.value = false
  }
}

async function send() {
  const text = draft.value.trim()
  if (!text || sending.value || !live.value ||
      ['starting', 'waiting_auth'].includes(props.status)) return
  if (!pendingSend || pendingSend.text !== text) pendingSend = { id: newAcpMessageId(), text }
  sending.value = true
  sendError.value = null
  try {
    await acpApi.send(props.sid, text, pendingSend.id)
    if (draft.value.trim() === text) draft.value = ''
    pendingSend = null
  } catch (caught) {
    sendError.value = `${formatApiError(caught)} · 可用同一消息 ID 安全重试`
  } finally {
    sending.value = false
  }
}

async function answer(interaction: AcpInteraction, response: Record<string, unknown>) {
  answering.value = interaction.id
  interactionError.value = null
  try {
    await acpApi.answer(props.sid, interaction, response)
    state.interactions.delete(interaction.id)
  } catch (caught) {
    interactionError.value = formatApiError(caught)
    await openConversation()
  } finally {
    answering.value = null
  }
}

async function cancelTurn() {
  cancelling.value = true
  try { await acpApi.cancel(props.sid) }
  catch (caught) { error.value = formatApiError(caught) }
  finally { cancelling.value = false }
}

watch(() => props.sid, () => { void openConversation() }, { immediate: true })
onBeforeUnmount(() => { generation += 1; clearConnection() })
</script>

<template>
  <div class="acp-panel">
    <div class="acp-meta">
      <span>{{ connected ? 'Live conversation' : loading ? 'Loading conversation…' : 'Reconnecting…' }}</span>
      <span v-if="state.sessionUsage">
        Context {{ usageValue(state.sessionUsage.context_used) }} / {{ usageValue(state.sessionUsage.context_size) }}
      </span>
      <span v-if="state.sessionUsage?.cumulative_cost_amount != null">
        Cost {{ state.sessionUsage.cumulative_cost_currency }} {{ usageValue(state.sessionUsage.cumulative_cost_amount) }}
      </span>
      <span v-if="latestUsage">Last turn {{ usageValue(latestUsage.total_tokens) }} tokens
        (in {{ usageValue(latestUsage.input_tokens) }}, out {{ usageValue(latestUsage.output_tokens) }})</span>
      <span v-if="!state.sessionUsage && !latestUsage">用量未提供</span>
    </div>
    <div v-if="error" class="acp-error">{{ error }} <button type="button" @click="openConversation">Retry</button></div>
    <div ref="scrollRef" class="acp-scroll">
      <button v-if="state.nextBeforeOrdinal" type="button" class="older"
        :disabled="loadingOlder" @click="loadOlder">
        {{ loadingOlder ? 'Loading…' : 'Load older messages' }}
      </button>
      <p v-if="!loading && !items.length" class="acp-empty">No messages yet.</p>
      <template v-for="item in items" :key="item.id">
        <ChatMessage v-if="item.kind === 'message' && (item.role === 'user' || item.role === 'assistant')"
          :role="item.role" :text="textOf(item)" :ts="item.created_at || ''" />
        <details v-else class="acp-detail">
          <summary>{{ titleOf(item) }} <small>{{ item.phase }}</small></summary>
          <p v-if="item.kind === 'thought'">{{ textOf(item) }}</p>
          <pre v-else>{{ detailOf(item) }}</pre>
        </details>
        <div v-if="item.kind === 'message' && Array.isArray(item.content.blocks) && item.content.blocks.length"
          class="acp-blocks">{{ item.content.blocks.length }} non-text content block(s) retained in history</div>
      </template>
      <div v-if="busy" class="acp-working">{{ status === 'waiting_auth' ? 'Waiting for approval…' : 'Agent working…' }}</div>
    </div>
    <div v-if="pending.length" class="acp-interactions">
      <AcpInteractionCard v-for="interaction in pending" :key="interaction.id"
        :interaction="interaction" :busy="answering === interaction.id"
        @answer="response => answer(interaction, response)" />
      <p v-if="interactionError" class="acp-error">{{ interactionError }}</p>
    </div>
    <div v-if="live" class="acp-composer">
      <textarea v-model="draft" rows="2" aria-label="Message" placeholder="Message the agent…"
        :disabled="status === 'starting' || status === 'waiting_auth'" @keydown.ctrl.enter.prevent="send" />
      <div class="acp-composer-actions">
        <span v-if="sendError" class="acp-error">{{ sendError }}</span>
        <span v-else class="acp-hint">Ctrl+Enter to send</span>
        <button v-if="features.includes('cancel_turn') && (status === 'running' || status === 'waiting_auth')"
          type="button" :disabled="cancelling" @click="cancelTurn">Cancel turn</button>
        <button type="button" :disabled="!draft.trim() || sending || status === 'starting' || status === 'waiting_auth'" @click="send">
          {{ sending ? 'Sending…' : sendError ? 'Retry send' : 'Send' }}
        </button>
      </div>
    </div>
    <div v-else class="acp-ended">Session ended. Conversation history remains available.</div>
  </div>
</template>

<style scoped>
.acp-panel { min-height: 0; flex: 1; display: flex; flex-direction: column; color: var(--ink); }
.acp-meta { display: flex; flex-wrap: wrap; gap: 10px; padding: 8px 14px; font-size: 11px; color: var(--ink-mute); border-bottom: 1px solid var(--border); }
.acp-scroll { flex: 1; min-height: 0; overflow: auto; padding: 14px 18px; }
.acp-empty, .acp-ended, .acp-working { color: var(--ink-mute); font-size: 13px; text-align: center; padding: 14px; }
.acp-detail { margin: 8px 0; padding: 8px 10px; border: 1px solid var(--border); border-radius: 8px; font-size: 12px; }
.acp-detail summary { cursor: pointer; }
.acp-detail small { color: var(--ink-mute); margin-left: 6px; }
.acp-detail pre { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 280px; overflow: auto; }
.acp-blocks { font-size: 11px; color: var(--ink-mute); margin-left: 12px; }
.acp-interactions { max-height: 45%; overflow: auto; display: grid; gap: 8px; padding: 10px 14px; border-top: 1px solid var(--border); }
/* Keep Send clear of the desktop feedback button fixed at the bottom right. */
.acp-composer { border-top: 1px solid var(--border); padding: 10px 68px 10px 14px; }
.acp-composer textarea { width: 100%; box-sizing: border-box; resize: vertical; min-height: 54px; padding: 8px; border: 1px solid var(--border); border-radius: 7px; background: var(--canvas); color: var(--ink); font: inherit; }
.acp-composer-actions { display: flex; align-items: center; gap: 8px; justify-content: flex-end; margin-top: 6px; }
.acp-composer button, .older, .acp-error button { border: 1px solid var(--border); border-radius: 7px; padding: 6px 10px; background: var(--card); color: var(--ink); cursor: pointer; }
.acp-composer button:disabled { opacity: .5; cursor: default; }
.acp-hint { color: var(--ink-mute); font-size: 11px; margin-right: auto; }
.acp-error { color: var(--pastel-red-fg, #b3261e); font-size: 12px; padding: 8px 12px; }
.older { display: block; margin: 0 auto 12px; }
</style>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  resourceMonitorApi,
  type PersonalResourceMetric,
  type ResourceMonitorSnapshot,
  type ResourcePoolKey,
} from '../api/resourceMonitor'

// Collapsed is NOT "nothing on screen" — the summary chip is the whole point
// of this widget, so it still has to poll. But a glanceable header number does
// not need 15s freshness, and every tick is one more parallel request on the
// tunnel (see CLAUDE.md on what fanning a view out over N requests does to its
// failure rate). So: fast while the popover is open, slow while it isn't.
const OPEN_POLL_MS = 15_000
const COLLAPSED_POLL_MS = 60_000
const POOLS: { key: ResourcePoolKey; label: string }[] = [
  { key: '4090', label: '4090' },
  { key: 'l20', label: 'L20' },
  { key: 'h20', label: 'H20' },
  { key: 'killable_cpu', label: '可杀 CPU' },
]
const GPU_POOLS: ResourcePoolKey[] = ['4090', 'l20', 'h20']

const snapshot = ref<ResourceMonitorSnapshot | null>(null)
const lastError = ref<string | null>(null)
const detailsOpen = ref(false)
let pollTimer: number | undefined

const poolRows = computed(() => {
  const current = snapshot.value
  if (!current) return []
  return POOLS.map(({ key, label }) => ({
    key,
    label,
    cluster: current.pools[key],
    mine: current.mine.by_pool[key],
  }))
})

function compact(value: number): string {
  if (Math.abs(value) < 1_000) return exact(value)
  return new Intl.NumberFormat('zh-CN', {
    notation: 'compact',
    maximumFractionDigits: 1,
  }).format(value)
}

function exact(value: number): string {
  return new Intl.NumberFormat('zh-CN', {
    maximumFractionDigits: Number.isInteger(value) ? 0 : 1,
  }).format(value)
}

function pair(metric: PersonalResourceMetric | null): string {
  if (!metric) return '—'
  return `${exact(metric.used_now)}/${exact(metric.allocated)}`
}

// The two halves of the chip carry OPPOSITE polarities: everything on the
// cluster side is what's left (unallocated), everything on the personal side is
// what's being consumed out of what I hold. Same row, same type, inverted
// meaning — which is why each half now gets a tag naming its polarity, and why
// the personal half sits in its own tinted pill instead of a third look-alike
// chip. `C2.5/8 · G0.7/1` compressed four facts into one blob and spelled CPU
// twice in two different notations.
//
// The denominator is context, not a reading, so it renders dimmed; the ratio
// renders as a bar because "am I holding GPUs I'm not using" is a comparison,
// and making the eye divide 0.7 by 1 is the part that wasn't clear.
const mineMetrics = computed(() => {
  const mine = snapshot.value
  if (!mine?.mine.active) return []
  const entries: [string, PersonalResourceMetric][] = [
    ['CPU', mine.mine.totals.cpu],
    ['GPU', mine.mine.totals.gpu],
  ]
  return entries.map(([label, metric]) => ({
    label,
    // Holding nothing is `—`, never `0/0`: a zero over a zero looks like a
    // measurement when it is actually the absence of one.
    held: metric.allocated > 0 ? exact(metric.allocated) : null,
    used: exact(metric.used_now),
    // Bursting above the request is routine under k8s (limit > request), so
    // the bar clamps rather than colouring it as an anomaly.
    pct: metric.allocated > 0
      ? Math.min(100, Math.max(0, (metric.used_now / metric.allocated) * 100))
      : 0,
  }))
})

// The namespace is GUESSED from the home directory name (`ws-<user>`), which
// is only a convention. When the guess is wrong the monitor answers 404 and
// every personal number comes back 0 — pixel-identical to a real workspace
// that simply has nothing running. Say which it is, and name the override.
const namespaceHint = computed(() => {
  const mine = snapshot.value?.mine
  if (!mine || mine.active) return ''
  return `namespace ${mine.namespace} 不存在（默认按 ws-<用户名> 猜的）` +
    '；用 CSM_RESOURCE_MONITOR_NAMESPACE 指定自己的'
})

const summaryTitle = computed(() =>
  lastError.value ||
  snapshot.value?.refresh_error ||
  namespaceHint.value ||
  '左边是集群还没被申请走的余量；右边底色块是我自己的 已用/已申请，条为两者之比。点击看分池详情',
)

function displayTime(value: string | null | undefined): string {
  if (!value) return '时间未知'
  // The monitor's timestamps are UTC but currently omit a zone suffix.
  const withZone = /(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value : `${value}Z`
  const date = new Date(withZone)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

async function poll(): Promise<void> {
  if (document.hidden) return
  try {
    snapshot.value = await resourceMonitorApi.current()
    lastError.value = null
  } catch (error) {
    lastError.value = error instanceof Error ? error.message : String(error)
  }
}

function restartTimer(): void {
  if (pollTimer !== undefined) window.clearInterval(pollTimer)
  pollTimer = window.setInterval(
    poll,
    detailsOpen.value ? OPEN_POLL_MS : COLLAPSED_POLL_MS,
  )
}

function onToggle(event: Event): void {
  detailsOpen.value = (event.target as HTMLDetailsElement).open
  // Opening must not wait out the remainder of a 60s tick — the detail table
  // is what the user just asked to look at.
  if (detailsOpen.value) void poll()
  restartTimer()
}

function onVisibilityChange(): void {
  if (!document.hidden) void poll()
}

onMounted(() => {
  void poll()
  restartTimer()
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onBeforeUnmount(() => {
  if (pollTimer !== undefined) window.clearInterval(pollTimer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <details
    class="resource-widget"
    :class="{ stale: snapshot?.stale, unavailable: !snapshot }"
    @toggle="onToggle"
  >
    <summary :title="summaryTitle">
      <template v-if="snapshot">
        <span class="half free-half" aria-label="集群余量">
          <span class="metric cpu-metric">
            <small>CPU</small><b>{{ compact(snapshot.totals.cpu.unallocated) }}</b>
          </span>
          <span class="metric" v-for="key in GPU_POOLS" :key="key">
            <small>{{ key === 'l20' ? 'L20' : key === 'h20' ? 'H20' : key }}</small>
            <b>{{ exact(snapshot.pools[key].gpu?.unallocated ?? 0) }}</b>
          </span>
        </span>
        <span class="half mine-half" aria-label="我的用量">
          <template v-if="snapshot.mine.active">
            <span class="metric gauge" v-for="m in mineMetrics" :key="m.label">
              <span class="gauge-row">
                <small>{{ m.label }}</small>
                <template v-if="m.held"><b>{{ m.used }}</b><i>/{{ m.held }}</i></template>
                <b v-else class="held-none">—</b>
              </span>
              <span class="gauge-track">
                <span class="gauge-fill" :style="{ width: `${m.pct}%` }"></span>
              </span>
            </span>
          </template>
          <b v-else class="no-namespace">无 namespace</b>
        </span>
        <span v-if="snapshot.stale" class="stale-dot" title="显示的是上次成功快照">●</span>
      </template>
      <span v-else class="metric unavailable-chip">
        <small>资源</small><b>—</b>
      </span>
    </summary>

    <div class="resource-popover">
      <template v-if="snapshot">
        <div class="popover-title">
          <strong>当前资源</strong>
          <span>余 = 还没被申请走 · 我 = 已用/已申请</span>
        </div>
        <table>
          <thead>
            <tr><th>资源池</th><th>CPU 余</th><th>GPU 余</th><th>我 CPU</th><th>我 GPU</th></tr>
          </thead>
          <tbody>
            <tr v-for="row in poolRows" :key="row.key">
              <th>{{ row.label }}</th>
              <td>{{ exact(row.cluster.cpu.unallocated) }}</td>
              <td>{{ row.cluster.gpu ? exact(row.cluster.gpu.unallocated) : '—' }}</td>
              <td>{{ pair(row.mine.cpu) }}</td>
              <td>{{ pair(row.mine.gpu) }}</td>
            </tr>
          </tbody>
          <tfoot>
            <tr>
              <th>合计</th>
              <td>{{ exact(snapshot.totals.cpu.unallocated) }}</td>
              <td>{{ exact(snapshot.totals.gpu.unallocated) }}</td>
              <td>{{ pair(snapshot.mine.totals.cpu) }}</td>
              <td>{{ pair(snapshot.mine.totals.gpu) }}</td>
            </tr>
          </tfoot>
        </table>
        <div class="popover-foot">
          <span v-if="snapshot.mine.active">
            {{ snapshot.mine.namespace }} · {{ snapshot.mine.pod_count }} Pods
          </span>
          <span v-else class="warn">{{ namespaceHint }}</span>
          <span :class="{ warn: snapshot.stale }">
            {{ snapshot.stale ? '旧快照' : '更新' }}
            {{ displayTime(snapshot.source_timestamps.summary || snapshot.fetched_at) }}
          </span>
        </div>
      </template>
      <div v-else class="resource-error">
        暂时无法读取集群资源<span v-if="lastError">：{{ lastError }}</span>
      </div>
    </div>
  </details>
</template>

<style scoped>
.resource-widget {
  position: relative;
  flex: none;
  color: var(--ink-mute);
  font-family: 'Geist Mono', monospace;
  font-size: 11px;
}
.resource-widget summary {
  display: flex;
  align-items: stretch;
  gap: 6px;
  /* Matched to WorktimeWidget's capsule, which sits right beside it — the
     gauge's label+bar stack is 15px, so it fits without growing the bar. */
  min-height: 28px;
  padding: 3px 4px 3px 9px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--canvas);
  cursor: pointer;
  list-style: none;
  white-space: nowrap;
  user-select: none;
}
.resource-widget summary::-webkit-details-marker { display: none; }
.resource-widget summary:hover { border-color: var(--ink-faint); }
.half {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
/* The two halves mean opposite things — left is what's LEFT, right is what I'm
   USING — so they must not look alike. With no wording to carry that, the
   filled pill is the whole of the distinction: it separates them before any
   character is read, and `x/y` vs a bare number does the rest. The polarity is
   spelled out in the summary tooltip and in the popover header. */
.mine-half {
  gap: 9px;
  padding: 0 9px;
  border-radius: 999px;
  background: var(--accent-soft-bg);
}
.metric {
  display: inline-flex;
  align-items: baseline;
  gap: 3px;
}
.gauge {
  flex-direction: column;
  align-items: stretch;
  justify-content: center;
  gap: 2px;
}
.gauge-row { display: flex; align-items: baseline; gap: 3px; }
.gauge-track {
  height: 2px;
  border-radius: 1px;
  background: color-mix(in srgb, var(--accent-soft-fg) 22%, transparent);
  overflow: hidden;
}
.gauge-fill {
  display: block;
  height: 100%;
  border-radius: 1px;
  background: var(--accent);
  transition: width 240ms ease;
}
.resource-widget small {
  color: var(--ink-faint);
  font-size: 9px;
  font-weight: 600;
}
.resource-widget b {
  color: var(--ink-2);
  font-weight: 550;
  font-variant-numeric: tabular-nums;
}
.mine-half b { color: var(--accent-soft-fg); font-weight: 650; }
/* Inside the tinted pill the neutral `--ink-faint` drops to ~2.5:1 — too weak
   for a 9px label. Recede by diluting the pill's OWN foreground instead, which
   holds its contrast in both themes. */
.mine-half small { color: color-mix(in srgb, var(--accent-soft-fg) 66%, transparent); }
/* Denominator = what I hold. It is context for the live number beside it, not
   a reading of its own, so it recedes. */
.mine-half i {
  color: color-mix(in srgb, var(--accent-soft-fg) 58%, transparent);
  font-size: 10px;
  font-style: normal;
  font-variant-numeric: tabular-nums;
}
.stale-dot { align-self: center; color: var(--pastel-yellow-fg); font-size: 8px; }
.unavailable-chip { align-items: center; }
.unavailable-chip b { color: var(--ink-faint); }
/* Holding no GPU at all is a normal state, not a warning — only a namespace
   that does not exist is. */
.mine-half b.held-none { color: var(--ink-faint); }
.mine-half b.no-namespace { color: var(--pastel-yellow-fg); }
/* Cores and cards are different units; the rule keeps the eye from reading
   `CPU 5413` and `4090 79` as one series. */
/* A pseudo-element, not `border-right`: the metric box is only as tall as its
   text (baseline-aligned inline-flex), so a border would draw a 12px stub
   beside a 20px pill. */
.cpu-metric { position: relative; padding-right: 9px; }
.cpu-metric::after {
  content: '';
  position: absolute;
  right: 0;
  top: 50%;
  width: 1px;
  height: 14px;
  transform: translateY(-50%);
  background: var(--border);
}
.resource-popover {
  position: absolute;
  z-index: 120;
  top: calc(100% + 8px);
  right: 0;
  width: min(560px, calc(100vw - 24px));
  padding: 12px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--card);
  box-shadow: var(--shadow-md);
}
.popover-title,
.popover-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.popover-title { margin-bottom: 10px; }
.popover-title strong { color: var(--ink); font-family: 'Newsreader', serif; font-size: 16px; }
.popover-title span,
.popover-foot { color: var(--ink-faint); font-size: 10px; }
table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
th, td { padding: 7px 8px; border-bottom: 1px solid var(--border); text-align: right; }
th:first-child { text-align: left; }
thead th { color: var(--ink-faint); font-size: 9px; font-weight: 600; }
tbody th { color: var(--ink-2); font-weight: 600; }
td { color: var(--ink-mute); }
tfoot th, tfoot td { color: var(--ink); font-weight: 650; border-bottom: 0; }
.popover-foot { margin-top: 9px; }
.popover-foot .warn { color: var(--pastel-yellow-fg); }
.resource-error { padding: 8px; color: var(--pastel-red-fg); line-height: 1.5; }
@media (max-width: 1120px) {
  .mine-half { display: none; }
}
@media (max-width: 820px) {
  .resource-widget { display: none; }
}
</style>

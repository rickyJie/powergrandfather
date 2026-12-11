<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import {
  resourceMonitorApi,
  type PersonalResourceMetric,
  type ResourceMonitorSnapshot,
  type ResourcePoolKey,
} from "@/api/resourceMonitor";

const props = defineProps<{ active: boolean }>();
const POLL_INTERVAL_MS = 15_000;
const GPU_POOLS: ResourcePoolKey[] = ["4090", "l20", "h20"];
const POOLS: { key: ResourcePoolKey; label: string }[] = [
  { key: "4090", label: "4090" },
  { key: "l20", label: "L20" },
  { key: "h20", label: "H20" },
  { key: "killable_cpu", label: "可杀 CPU" },
];

const snapshot = ref<ResourceMonitorSnapshot | null>(null);
const lastError = ref<string | null>(null);
let timer: number | undefined;

const rows = computed(() => {
  if (!snapshot.value) return [];
  return POOLS.map(({ key, label }) => ({
    key,
    label,
    cluster: snapshot.value!.pools[key],
    mine: snapshot.value!.mine.by_pool[key],
  }));
});

function exact(value: number): string {
  return new Intl.NumberFormat("zh-CN", {
    maximumFractionDigits: Number.isInteger(value) ? 0 : 1,
  }).format(value);
}

function compact(value: number): string {
  if (Math.abs(value) < 1_000) return exact(value);
  return new Intl.NumberFormat("zh-CN", {
    notation: "compact",
    maximumFractionDigits: 1,
  }).format(value);
}

function pair(metric: PersonalResourceMetric | null): string {
  return metric ? `${exact(metric.used_now)}/${exact(metric.allocated)}` : "—";
}

// Kept in step with the desktop widget (frontend/src/components/ResourceWidget
// .vue), where the reasoning lives: the cluster line is what's LEFT and the
// personal line is what's BEING USED, so they must not share a look. `C2.5/8 ·
// G0.7/1` also spelled CPU twice in two notations within one row.
const mineMetrics = computed(() => {
  const mine = snapshot.value;
  if (!mine?.mine.active) return [];
  const entries: [string, PersonalResourceMetric][] = [
    ["CPU", mine.mine.totals.cpu],
    ["GPU", mine.mine.totals.gpu],
  ];
  return entries.map(([label, metric]) => ({
    label,
    held: metric.allocated > 0 ? exact(metric.allocated) : null,
    used: exact(metric.used_now),
    pct:
      metric.allocated > 0
        ? Math.min(100, Math.max(0, (metric.used_now / metric.allocated) * 100))
        : 0,
  }));
});

async function poll(): Promise<void> {
  if (!props.active || document.hidden) return;
  try {
    snapshot.value = await resourceMonitorApi.current();
    lastError.value = null;
  } catch (error) {
    lastError.value = error instanceof Error ? error.message : String(error);
  }
}

function stop(): void {
  if (timer !== undefined) window.clearInterval(timer);
  timer = undefined;
}

function start(): void {
  stop();
  void poll();
  timer = window.setInterval(poll, POLL_INTERVAL_MS);
}

function onVisibilityChange(): void {
  if (props.active && !document.hidden) void poll();
}

watch(
  () => props.active,
  (active) => (active ? start() : stop()),
  { immediate: true },
);

onMounted(() => document.addEventListener("visibilitychange", onVisibilityChange));
onBeforeUnmount(() => {
  stop();
  document.removeEventListener("visibilitychange", onVisibilityChange);
});
</script>

<template>
  <details class="resource-summary" :class="{ stale: snapshot?.stale }">
    <summary :title="lastError || snapshot?.refresh_error || '点击查看完整分池资源'">
      <template v-if="snapshot">
        <span class="cluster-line">
          <span><small>CPU</small><b>{{ compact(snapshot.totals.cpu.unallocated) }}</b></span>
          <span v-for="key in GPU_POOLS" :key="key">
            <small>{{ key === "l20" ? "L20" : key === "h20" ? "H20" : key }}</small>
            <b>{{ exact(snapshot.pools[key].gpu?.unallocated ?? 0) }}</b>
          </span>
          <i v-if="snapshot.stale">●</i>
        </span>
        <span v-if="snapshot.mine.active" class="mine-line mine-pill">
          <span v-for="m in mineMetrics" :key="m.label" class="gauge">
            <span class="gauge-row">
              <small>{{ m.label }}</small>
              <template v-if="m.held"><b>{{ m.used }}</b><u>/{{ m.held }}</u></template>
              <b v-else class="held-none">—</b>
            </span>
            <span class="gauge-track">
              <span class="gauge-fill" :style="{ width: `${m.pct}%` }"></span>
            </span>
          </span>
          <span class="pods">{{ snapshot.mine.pod_count }} Pods</span>
        </span>
        <!-- The namespace is guessed as `ws-<home dir name>`. A wrong guess
             404s and zeroes every personal number, which renders exactly like
             an idle workspace — so say so instead of showing 0/0. -->
        <span v-else class="mine-line no-namespace">
          namespace {{ snapshot.mine.namespace }} 不存在
        </span>
      </template>
      <span v-else class="unavailable">资源暂不可用</span>
    </summary>

    <div v-if="snapshot" class="resource-detail">
      <div class="detail-head"><span>池</span><span>CPU余</span><span>GPU余</span><span>我CPU</span><span>我GPU</span></div>
      <div v-for="row in rows" :key="row.key" class="detail-row">
        <b>{{ row.label }}</b>
        <span>{{ exact(row.cluster.cpu.unallocated) }}</span>
        <span>{{ row.cluster.gpu ? exact(row.cluster.gpu.unallocated) : "—" }}</span>
        <span>{{ pair(row.mine.cpu) }}</span>
        <span>{{ pair(row.mine.gpu) }}</span>
      </div>
      <div class="detail-foot" :class="{ 'no-namespace': !snapshot.mine.active }">
        <template v-if="snapshot.mine.active">
          {{ snapshot.mine.namespace }}{{ snapshot.stale ? " · 旧快照" : "" }}
        </template>
        <template v-else>
          默认按 ws-&lt;用户名&gt; 猜的；用 CSM_RESOURCE_MONITOR_NAMESPACE 指定自己的
        </template>
      </div>
    </div>
    <div v-else-if="lastError" class="resource-error">{{ lastError }}</div>
  </details>
</template>

<style scoped>
.resource-summary {
  margin: 0 10px 6px;
  border: 1px solid var(--outline-soft);
  border-radius: 11px;
  background: var(--surface-2);
  color: var(--ink-mute);
  font-family: var(--font-mono);
  font-size: 11px;
}
.resource-summary summary {
  display: grid;
  gap: 4px;
  padding: 8px 10px;
  cursor: pointer;
  list-style: none;
  user-select: none;
}
.resource-summary summary::-webkit-details-marker { display: none; }
.cluster-line {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 7px;
}
.cluster-line > span { display: inline-flex; align-items: baseline; gap: 3px; }
small { color: var(--ink-faint); font-size: 9px; font-weight: 700; }
b { color: var(--ink); font-weight: 650; font-variant-numeric: tabular-nums; }
.cluster-line i { color: var(--van-warning-color); font-size: 7px; font-style: normal; }
.mine-line { color: var(--ink-faint); font-variant-numeric: tabular-nums; }
.no-namespace { color: var(--van-warning-color); }
/* The two rows mean opposite things — the cluster row is what is LEFT, this
   one is what is BEING USED. With no wording to carry that, the filled pill is
   the whole of the distinction, backed by `x/y` vs a bare number. */
.mine-pill {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 7px;
  padding: 5px 8px;
  border-radius: 8px;
  background: var(--accent-soft-bg);
}
.mine-pill b { color: var(--accent-soft-fg); }
/* Inside the tinted pill the neutral `--ink-faint` drops to ~2.5:1 — too weak
   for a 9px label. Recede by diluting the pill's OWN foreground instead, which
   holds its contrast in both themes. */
.mine-pill small,
.mine-pill b.held-none {
  color: color-mix(in srgb, var(--accent-soft-fg) 66%, transparent);
}
/* The denominator is what I hold — context for the live number, not a reading
   of its own. */
.mine-pill u {
  color: color-mix(in srgb, var(--accent-soft-fg) 58%, transparent);
  font-size: 10px;
  text-decoration: none;
}
.gauge { display: flex; flex-direction: column; gap: 2px; min-width: 58px; }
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
}
.pods { color: var(--ink-faint); font-size: 10px; }
.unavailable { color: var(--ink-faint); text-align: center; }
.resource-detail { padding: 0 10px 8px; border-top: 1px solid var(--outline-soft); }
.detail-head,
.detail-row {
  display: grid;
  grid-template-columns: 1.25fr repeat(4, 1fr);
  gap: 5px;
  align-items: center;
  padding: 6px 0;
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.detail-head { color: var(--ink-faint); font-size: 9px; }
.detail-row { border-top: 1px solid var(--outline-soft); }
.detail-head span:first-child,
.detail-row b { text-align: left; }
.detail-foot { padding-top: 5px; color: var(--ink-faint); font-size: 9px; }
.resource-error { padding: 0 10px 8px; color: var(--van-danger-color); line-height: 1.4; }
</style>

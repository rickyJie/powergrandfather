<script setup lang="ts">
import { ref, computed, onBeforeUnmount, watch } from "vue";

/**
 * Everything needed to render a subagent card honestly. Built by
 * MessageStream.subagentFor — see there for why `state` is never derived from
 * the result's `ok` flag.
 */
export interface SubagentInfo {
  agentId: string;
  label: string;
  desc: string;
  async: boolean;
  state: "running" | "done" | "failed";
  statusWord?: string;
  tool?: string;
  toolArg?: string;
  startedIso?: string;
  durationMs?: number;
  records?: number;
  steps?: number;
}

interface Props {
  tool: string;
  toolId: string;
  input: unknown;
  ts?: string;
  /** Attached tool_use_result, if the paired result event has arrived. */
  result?: { ok: boolean | null; preview: string } | null;
  /** Present only when this call launched a subagent. */
  subagent?: SubagentInfo;
}

const props = defineProps<Props>();
const emit = defineEmits<{ (e: "openSubagent", agentId: string): void }>();
const expanded = ref(false);

const inputStr = computed(() => {
  try {
    return JSON.stringify(props.input, null, 2);
  } catch {
    return String(props.input);
  }
});

// For an Agent call the `input` IS the prompt, so dumping it as JSON buries the
// one thing worth reading in braces and escaped newlines.
const promptText = computed(() => {
  const inp = props.input as Record<string, unknown> | null;
  const p = inp && typeof inp.prompt === "string" ? inp.prompt : "";
  return p.trim();
});

// A concise one-line argument summary for the collapsed row. Prefer the field
// that best identifies the call (path / command / pattern / url…), else the
// first primitive value, else a compact JSON blob. Kept short; the row uses
// rtl truncation so the tail (usually a filename) stays visible.
const argPreview = computed(() => {
  const inp = props.input;
  if (inp == null) return "";
  if (typeof inp !== "object") return String(inp);
  const o = inp as Record<string, unknown>;
  const keys = [
    "file_path",
    "path",
    "command",
    "pattern",
    "query",
    "url",
    "prompt",
    "description",
    "name",
  ];
  for (const k of keys) {
    const v = o[k];
    if (typeof v === "string" && v.trim()) return v.trim();
  }
  for (const v of Object.values(o)) {
    if (typeof v === "string" && v.trim()) return v.trim();
    if (typeof v === "number" || typeof v === "boolean") return String(v);
  }
  try {
    return JSON.stringify(inp);
  } catch {
    return "";
  }
});

const statusClass = computed(() => {
  const s = props.subagent;
  if (s) {
    if (s.state === "running") return "pending";
    return s.state === "failed" ? "err" : "ok";
  }
  return props.result ? (props.result.ok === null ? "returned" : props.result.ok ? "ok" : "err") : "pending";
});

// ── the running clock ──────────────────────────────────────────────────────
// Ticks locally rather than from the server. The progress frames arrive at most
// every 2s and only when something moved, so a timer driven by them would sit
// still through a long tool call; and pushing a frame per second down the
// tunnel to animate a counter is exactly the traffic the poller avoids.
const now = ref(Date.now());
let timer: ReturnType<typeof setInterval> | null = null;

function stopClock() {
  if (timer !== null) {
    clearInterval(timer);
    timer = null;
  }
}

watch(
  () => props.subagent?.state === "running" && !!props.subagent?.startedIso,
  (ticking) => {
    stopClock();
    if (!ticking) return;
    now.value = Date.now();
    timer = setInterval(() => (now.value = Date.now()), 1000);
  },
  { immediate: true }
);
onBeforeUnmount(stopClock);

function humanMs(ms: number): string {
  const total = Math.max(0, Math.round(ms / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const sec = total % 60;
  if (h > 0) return `${h}h${String(m).padStart(2, "0")}m`;
  // Under an hour, seconds still matter: the median agent runs about four
  // minutes, so "4m" alone would look frozen for a whole minute at a time.
  return `${m}:${String(sec).padStart(2, "0")}`;
}

const elapsed = computed(() => {
  const s = props.subagent;
  if (!s) return "";
  if (s.state === "running") {
    if (!s.startedIso) return "";
    const started = Date.parse(s.startedIso);
    if (!Number.isFinite(started)) return "";
    return humanMs(now.value - started);
  }
  return s.durationMs === undefined ? "" : humanMs(s.durationMs);
});

// Line 2 exists only while it earns its place. A finished agent collapses back
// to the same single dense line every other tool card uses.
const showActivity = computed(
  () => props.subagent?.state === "running"
);

const headline = computed(() => {
  const s = props.subagent;
  if (!s) return argPreview.value;
  return [s.label, s.desc].filter(Boolean).join(" · ") || argPreview.value;
});
</script>

<template>
  <div class="tool-card" :class="{ open: expanded, agent: !!subagent }">
    <!-- Collapsed: single dense line. Never a multi-line pre by default. -->
    <button type="button" class="tool-row" @click="expanded = !expanded">
      <span class="zap">{{ subagent ? "🧠" : "⚡" }}</span>
      <span class="t-name">{{ tool }}</span>
      <span class="t-arg" dir="rtl" :title="headline">{{ headline }}</span>
      <span v-if="elapsed" class="t-time">{{ elapsed }}</span>
      <span :class="['t-status', statusClass]">
        <template v-if="subagent">
          <template v-if="subagent.state === 'running'">◐</template>
          <template v-else-if="subagent.state === 'failed'">✕</template>
          <template v-else>✓</template>
        </template>
        <template v-else-if="!result">·</template>
        <template v-else-if="result.ok === null">—</template>
        <template v-else-if="result.ok">✓</template>
        <template v-else>✕</template>
      </span>
    </button>

    <!-- Live activity, second line, running agents only. -->
    <div v-if="showActivity" class="agent-activity">
      <span class="spin">◐</span>
      <template v-if="subagent?.tool">
        <span class="a-tool">{{ subagent.tool }}</span>
        <span v-if="subagent.toolArg" class="a-arg" dir="rtl">{{
          subagent.toolArg
        }}</span>
      </template>
      <!-- No unanswered call: it is between steps, which is a real state and
           reads better than a stale tool name. -->
      <span v-else class="a-idle">思考中…</span>
    </div>

    <div v-if="expanded" class="tool-detail">
      <template v-if="subagent">
        <div class="section-label">prompt</div>
        <pre class="section-code">{{ promptText || inputStr }}</pre>
        <div class="agent-meta">
          <span v-if="subagent.statusWord" class="meta-warn">{{
            subagent.statusWord
          }}</span>
          <span v-if="subagent.records">{{ subagent.records }} 条记录</span>
          <span v-if="subagent.steps">{{ subagent.steps }} 步</span>
        </div>
        <button
          type="button"
          class="open-agent"
          @click.stop="emit('openSubagent', subagent.agentId)"
        >
          查看完整过程 ›
        </button>
      </template>
      <template v-else>
        <div class="section-label">input</div>
        <pre class="section-code">{{ inputStr }}</pre>
      </template>
      <template v-if="result">
        <div class="section-label">result ({{ result.ok === null ? "returned" : result.ok ? "ok" : "error" }})</div>
        <pre class="section-code">{{ result.preview }}</pre>
      </template>
      <div v-else-if="!subagent" class="section-label pending">
        waiting for result…
      </div>
    </div>
  </div>
</template>

<style scoped>
.tool-card {
  margin: 6px 14px;
  background: var(--surface-1);
  border: 1px solid var(--outline-soft);
  border-radius: 10px;
  overflow: hidden;
}
.tool-card.agent {
  border-color: var(--outline);
}
.tool-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 7px 10px;
  background: transparent;
  border: none;
  cursor: pointer;
  text-align: left;
  font-size: 12.5px;
  color: var(--text);
}
.zap {
  font-size: 13px;
  line-height: 1;
  filter: saturate(0.9);
}
.t-name {
  font-family: var(--font-mono);
  font-weight: 600;
  flex-shrink: 0;
  color: var(--text);
}
.t-arg {
  font-family: var(--font-mono);
  color: var(--text-soft);
  flex: 1;
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  /* rtl keeps the tail (filename) visible when truncated */
  text-align: left;
}
.t-time {
  flex-shrink: 0;
  font-family: var(--font-mono);
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
  color: var(--text-soft);
}
.t-status {
  flex-shrink: 0;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
.t-status.ok {
  color: var(--success);
}
.t-status.err {
  color: var(--danger);
}
.t-status.pending {
  color: var(--text-faint);
}

.agent-activity {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 0 10px 7px 30px;
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--text-soft);
  min-width: 0;
}
.spin {
  display: inline-block;
  animation: spin 1.6s linear infinite;
  color: var(--text-faint);
}
@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
/* A phone that asks for less motion gets a static glyph, not a spinner it
   cannot turn off. */
@media (prefers-reduced-motion: reduce) {
  .spin {
    animation: none;
  }
}
.a-tool {
  font-weight: 600;
  flex-shrink: 0;
}
.a-arg {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  text-align: left;
  color: var(--text-faint);
}
.a-idle {
  color: var(--text-faint);
}

.tool-detail {
  padding: 0 10px 10px;
  border-top: 1px solid var(--outline-soft);
}
.section-label {
  margin-top: 8px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.6px;
  text-transform: uppercase;
  color: var(--text-faint);
}
.section-label.pending {
  font-weight: 400;
  font-style: italic;
  text-transform: none;
}
.section-code {
  margin: 4px 0 0;
  padding: 8px 10px;
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 1.45;
  background: var(--surface-2);
  border-radius: 8px;
  max-height: 240px;
  overflow-y: auto;
  white-space: pre-wrap;
  word-break: break-all;
  color: var(--text);
}
.agent-meta {
  display: flex;
  gap: 10px;
  margin-top: 8px;
  font-size: 11.5px;
  color: var(--text-faint);
}
.meta-warn {
  color: var(--danger);
}
.open-agent {
  display: block;
  width: 100%;
  margin-top: 10px;
  padding: 10px;
  background: var(--surface-2);
  border: 1px solid var(--outline-soft);
  border-radius: 8px;
  color: var(--text);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}
.open-agent:active {
  background: var(--surface-1);
}
</style>

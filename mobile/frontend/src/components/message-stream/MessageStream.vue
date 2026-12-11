<script setup lang="ts">
import { ref, computed, watch, nextTick, onMounted, onBeforeUnmount } from "vue";
import type {
  SessionNode,
  SubagentState,
  TranscriptEvent,
  ToolUseStartEvent,
  ToolUseResultEvent,
} from "@/api/ws-events";
import MessageBubble from "./MessageBubble.vue";
import ToolUseBubble from "./ToolUseBubble.vue";
import { preloadHighlighter } from "@/lib/markdown";
import {
  activeNodeIndex,
  followWindow,
  pageWindow,
  slotFraction,
  RAIL_WINDOW,
} from "@/lib/rail";
import { rememberScroll, recallScroll, type ScrollAnchor } from "@/lib/scrollMemory";
import { haptic } from "@/stores/ui";

interface Props {
  events: TranscriptEvent[];
  status?: string;
  loading?: boolean;
  /** When true, always auto-scroll to bottom on new events (overrides pin). */
  forcePin?: boolean;
  /** Older history exists on the server before what's loaded (show the button). */
  canLoadOlder?: boolean;
  /** An older-page request is in flight. */
  loadingOlder?: boolean;
  /**
   * Every human-typed message in the WHOLE transcript, for the jump rail —
   * including messages that haven't been paged in. Built server-side because
   * `events` is only the loaded tail, and a rail that indexes the tail claims
   * to be a session timeline while covering the last few turns.
   */
  nodes?: SessionNode[];
  /** Index of `events[0]` within the server's full history. */
  offset?: number;
  /** Server-side event count — the denominator for rail positions. */
  total?: number;
  /**
   * Live state of this session's subagents, keyed by agent id. Only an ASYNC
   * agent needs it: its result reached the transcript at launch and says
   * nothing afterwards. A sync agent's result is filed at completion and
   * already carries its duration and step count.
   */
  subagents?: Record<string, SubagentState>;
  /**
   * Which conversation these events belong to.
   *
   * This component is NOT remounted on a session switch — the parent keeps it
   * alive and swaps `events` — so without an identity it cannot tell "twelve
   * more messages arrived" from "you are now reading something else". It is
   * the key the reading position is remembered under; empty disables that.
   */
  sessionKey?: string;
}

const props = withDefaults(defineProps<Props>(), {
  loading: false,
  forcePin: false,
  canLoadOlder: false,
  loadingOlder: false,
  nodes: () => [],
  offset: 0,
  total: 0,
  subagents: () => ({}),
  sessionKey: "",
});

const emit = defineEmits<{
  (e: "loadOlder"): void;
  /** Page back far enough that the event at `index` is loaded. */
  (e: "loadUntil", index: number): void;
  /** Open a local file link without leaving the mobile chat. */
  (e: "previewFile", target: { path: string; line: number | null }): void;
  /** Open a subagent's own transcript full-screen. */
  (e: "openSubagent", agentId: string): void;
}>();

const scrollEl = ref<HTMLElement | null>(null);
const contentEl = ref<HTMLElement | null>(null);
const userScrolledUp = ref(false);
const newCount = ref(0);
const showJumpButton = computed(() => userScrolledUp.value && !props.forcePin);

// "Thinking…" while the newest event is a user turn / an in-flight tool call
// (i.e. we're waiting for the assistant to respond).
const isThinking = computed(() => {
  if (props.status !== undefined) return props.status === "running" || props.status === "starting";
  const last = props.events[props.events.length - 1];
  return !!last && (last.type === "user_message" || last.type === "tool_use_start");
});

// Pair up tool_use_start with its tool_use_result by tool_id, then render
// each in the linear order of the tool_use_start.
// Flatten fields into the row so the template avoids TS narrowing tricks
// (vue-tsc rejects `as` casts inside template expressions).
type BubbleRow = {
  key: string;
  kind: "bubble";
  role: "user" | "assistant" | "system";
  text: string;
  ts?: string;
  /** role "user" but not typed by the user — see UserMessageEvent.injected. */
  injected?: boolean;
  /** role "system" reporting something that failed — see SystemNoteEvent. */
  level?: "warning";
};
type ToolRow = {
  key: string;
  kind: "tool";
  tool: string;
  toolId: string;
  input: unknown;
  ts?: string;
  result: { ok: boolean | null; preview: string } | null;
  /** Set only when this card launched a subagent — see `subagentFor`. */
  subagent?: SubagentInfo;
};
/**
 * Everything the card needs to stop lying about a subagent.
 *
 * `state` is never derived from `result.ok`: all 124 sync agent results in the
 * corpus carry is_error=false, including one that failed outright, and an async
 * result is filed at LAUNCH so its "success" describes the spawn. The order of
 * preference below is the same one the backend module documents — the
 * completion note first because it is exact, then the sync result's own stats,
 * then the live probe.
 */
type SubagentInfo = {
  agentId: string;
  label: string;
  desc: string;
  async: boolean;
  state: "running" | "done" | "failed";
  /** killed / stopped / failed — shown verbatim, never flattened to "error". */
  statusWord?: string;
  tool?: string;
  toolArg?: string;
  startedIso?: string;
  durationMs?: number;
  records?: number;
  steps?: number;
};
type Row = BubbleRow | ToolRow;

// Stable per-event key, keyed by object IDENTITY (not array index). Index keys
// (`bub-${i}`) broke when older history is prepended: every row's index shifts,
// so Vue reused the wrong component instances (fold/expand state bled between
// messages) and the prepend scroll-anchor was fooled. An event object keeps the
// same reference across re-renders, and a prepend inserts NEW objects while
// leaving existing ones untouched — so this key is invariant under prepend.
let keySeq = 0;
const keyMap = new WeakMap<object, string>();
function stableKey(e: object): string {
  let k = keyMap.get(e);
  if (!k) {
    k = `e${++keySeq}`;
    keyMap.set(e, k);
  }
  return k;
}

/** ms between two transcript timestamps, or undefined if either is unusable. */
function spanMs(from?: string, to?: string): number | undefined {
  if (!from || !to) return undefined;
  const a = Date.parse(from);
  const b = Date.parse(to);
  return Number.isFinite(a) && Number.isFinite(b) && b >= a ? b - a : undefined;
}

function subagentFor(
  start: ToolUseStartEvent,
  result: ToolUseResultEvent | null,
  note: { task_status?: string } | undefined,
  live: SubagentState | undefined
): SubagentInfo | undefined {
  const agentId = result?.agent_id;
  if (!agentId) return undefined;
  const input = (start.input ?? {}) as Record<string, unknown>;
  // The type is on whichever side of the pair carries it: a sync result has
  // `agentType`, an async one does not and the tool_use input has
  // `subagent_type`. Neither shape has both.
  const label =
    result?.agent_type ??
    (typeof input.subagent_type === "string" ? input.subagent_type : "") ??
    "";
  const desc =
    result?.agent_desc ??
    (typeof input.description === "string" ? input.description : "") ??
    "";

  let state: SubagentInfo["state"] = "running";
  let statusWord: string | undefined;
  let durationMs: number | undefined;

  if (note?.task_status) {
    // Exact, and the only signal for 123 of 204 async launches.
    const ok = note.task_status === "completed";
    state = ok ? "done" : "failed";
    if (!ok) statusWord = note.task_status;
  } else if (typeof result?.agent_duration_ms === "number") {
    // A sync result exists only because the agent finished.
    state = "done";
    durationMs = result.agent_duration_ms;
  } else if (live?.status === "ended") {
    state = "done";
  }

  if (durationMs === undefined && live) {
    durationMs = spanMs(live.started, live.updated);
  }

  return {
    agentId,
    label,
    desc,
    async: result?.agent_async ?? false,
    state,
    statusWord,
    // Only meaningful while it is working; a stale "current tool" on a finished
    // card reads as though it were still in that call.
    tool: state === "running" ? live?.tool : undefined,
    toolArg: state === "running" ? live?.tool_arg : undefined,
    startedIso: live?.started,
    durationMs,
    records: live?.records,
    steps: result?.agent_tool_count ?? live?.tools,
  };
}

const rows = computed<Row[]>(() => {
  const resultsByToolId = new Map<string, ToolUseResultEvent>();
  // A task-notification names the tool_use it answers. For an async subagent
  // that is the ONLY record in this transcript saying it stopped.
  const notesByToolId = new Map<string, { task_status?: string }>();
  for (const e of props.events) {
    if (e.type === "tool_use_result") {
      resultsByToolId.set(e.tool_id, e);
    } else if (e.type === "system_note" && e.tool_id) {
      notesByToolId.set(e.tool_id, { task_status: e.task_status });
    }
  }

  const out: Row[] = [];
  for (let i = 0; i < props.events.length; i++) {
    const e = props.events[i];
    if (e.type === "tool_use_result") continue;
    if (e.type === "tool_use_start") {
      const r = resultsByToolId.get(e.tool_id) ?? null;
      const sub = subagentFor(
        e,
        r,
        notesByToolId.get(e.tool_id),
        r?.agent_id ? props.subagents[r.agent_id] : undefined
      );
      out.push({
        key: `tool-${e.tool_id}`,
        kind: "tool",
        tool: e.tool,
        toolId: e.tool_id,
        input: e.input,
        ts: e.ts,
        // An async agent's "result" is the launch receipt — internal metadata
        // that opens by telling you not to quote it. Showing it as the outcome
        // is worse than showing nothing, because it reads like one.
        result:
          r && !(sub && sub.async) ? { ok: r.ok, preview: r.preview } : null,
        subagent: sub,
      });
    } else if (e.type === "user_message") {
      // `injected` = filed under role "user" by the CLI, not typed by the user
      // (a skill preamble, the post-compaction recap, a `claude -p` prompt CSM
      // or a cron job issued). Rendering those in the sage right-aligned card
      // put words in the user's mouth — a token-alert agent's prompt read as
      // something they had just sent. They stay in the transcript, in the
      // muted system style that says "the machine did this".
      out.push({
        key: stableKey(e),
        kind: "bubble",
        role: e.injected ? "system" : "user",
        text: e.text,
        ts: e.ts,
        injected: e.injected,
      });
    } else if (e.type === "assistant_text") {
      out.push({
        key: stableKey(e),
        kind: "bubble",
        role: "assistant",
        text: e.text,
        ts: e.ts,
      });
    } else if (e.type === "text") {
      out.push({ key: stableKey(e), kind: "bubble", role: "assistant", text: e.text });
    } else if (e.type === "system_note") {
      out.push({
        key: stableKey(e),
        kind: "bubble",
        role: "system",
        text: e.text,
        ts: e.ts,
        level: e.level,
      });
    }
  }
  return out;
});

// The newest assistant bubble is the "live" one: never auto-folded, fades in,
// and carries the trailing blink cursor.
const latestAssistantKey = computed<string | null>(() => {
  for (let i = rows.value.length - 1; i >= 0; i--) {
    const r = rows.value[i];
    if (r.kind === "bubble" && r.role === "assistant") return r.key;
  }
  return null;
});

// Right-edge navigator rail: one node per USER message I actually TYPED, so you
// can jump straight to any question you asked. Two kinds of role-"user" text
// are NOT mine and get no node:
//   - slash commands (/compact, /clear, /model …) — control chrome
//   - `injected` records — a skill's preamble, the post-compaction recap, the
//     auto-continue nudge. Claude files these under role "user" (the server
//     drops these from `nodes` before we see them).
// Assistant replies never had nodes.
//
// The index spans the WHOLE session, not the loaded tail. A node whose message
// hasn't been paged in yet still gets a dot — tapping it pages back and then
// jumps, which is the point of a jump rail.
function isSlashCommand(text: string): boolean {
  // Matches "/name" or "/name args" but NOT a path like "/repo/…"
  // (a path has a second "/" where a command has whitespace or end-of-string).
  return /^\/[a-zA-Z][\w-]*(\s|$)/.test(text.trimStart());
}

interface RailNode {
  /** Index within the server's full event array. */
  i: number;
  text: string;
  /** Position in `props.events`, or -1 when this message isn't loaded yet. */
  pos: number;
}

const userNodes = computed<RailNode[]>(() =>
  (props.nodes ?? [])
    .filter((n) => !!n.text.trim() && !isSlashCommand(n.text))
    .map((n) => {
      const p = n.i - props.offset;
      const e = p >= 0 && p < props.events.length ? props.events[p] : undefined;
      // Verify rather than trust the arithmetic: an optimistic echo the JSONL
      // hasn't reconciled yet sits in `events` without being in the server's
      // count, which shifts everything after it by one. Scanning a small
      // neighbourhood re-locks onto the right message instead of scrolling to
      // whatever happens to be adjacent.
      if (e?.type === "user_message") return { i: n.i, text: n.text, pos: p };
      return { i: n.i, text: n.text, pos: relocate(n, p) };
    })
);

/** Nearest user_message to `p` whose text matches the node. -1 if not loaded. */
function relocate(n: SessionNode, p: number): number {
  const ev = props.events;
  const snippet = n.text.trim().slice(0, 40);
  for (let d = 1; d <= 4; d++) {
    for (const q of [p - d, p + d]) {
      const e = q >= 0 && q < ev.length ? ev[q] : undefined;
      if (e?.type === "user_message" && e.text.trim().startsWith(snippet)) return q;
    }
  }
  return -1;
}

/** The subset with a message on screen — the only ones we can measure. */
const loadedNodes = computed(() => userNodes.value.filter((n) => n.pos >= 0));

/** DOM key for a rail node, via the row key of the event it points at. */
function nodeKey(n: RailNode): string | null {
  if (n.pos < 0) return null;
  const e = props.events[n.pos];
  return e ? stableKey(e) : null;
}

// One-line preview of a node's message, for the floating hint on tap.
function nodePreview(text: string): string {
  const t = text.replace(/\s+/g, " ").trim();
  return t.length > 42 ? t.slice(0, 42) + "…" : t;
}
// Floating hint shown briefly when a node is tapped, so anonymous dots reveal
// which message they point at (title= tooltips never fire on touch).
const railHint = ref<{ text: string; top: string } | null>(null);
let hintTimer: number | null = null;
function flashHint(text: string, top: string) {
  railHint.value = { text: nodePreview(text), top };
  if (hintTimer !== null) clearTimeout(hintTimer);
  hintTimer = window.setTimeout(() => (railHint.value = null), 1800);
}

// The rail is a WINDOW over the message list — RAIL_WINDOW evenly spaced dots,
// always in the same places — not a map of the whole session. See lib/rail.ts.
//
// Starts past the end on purpose: `clampWindowStart` pins that to the newest
// messages, which is where the view opens. Starting at 0 would show the oldest
// window for the frame before the first measurement lands, so the rail visibly
// snapped from one end to the other on every mount.
const windowStart = ref(Number.MAX_SAFE_INTEGER);

/** The slice actually on the rail, tagged with each node's global index. */
const visibleNodes = computed(() => {
  const all = userNodes.value;
  if (all.length <= RAIL_WINDOW) return all.map((n, g) => ({ node: n, g }));
  const s = clampWindowStart(windowStart.value);
  return all.slice(s, s + RAIL_WINDOW).map((n, k) => ({ node: n, g: s + k }));
});

function clampWindowStart(s: number): number {
  const max = Math.max(0, userNodes.value.length - RAIL_WINDOW);
  return Math.min(Math.max(s, 0), max);
}

/** More messages than slots — the only case with a window to move or chart. */
const windowed = computed(() => userNodes.value.length > RAIL_WINDOW);
const hasNewerOffscreen = computed(
  () =>
    windowed.value &&
    clampWindowStart(windowStart.value) + RAIL_WINDOW < userNodes.value.length
);
const hasOlderOffscreen = computed(
  () => windowed.value && clampWindowStart(windowStart.value) > 0
);

// Session bar geometry, as percentages of the strip. The thumb has a floor so
// that on a 200-turn session it stays visible while still reading as "you can
// see almost none of this".
const MIN_THUMB_PX = 24;
const thumbStyle = computed(() => {
  const n = userNodes.value.length || 1;
  return {
    top: `${(clampWindowStart(windowStart.value) / n) * 100}%`,
    height: `max(${MIN_THUMB_PX}px, ${(RAIL_WINDOW / n) * 100}%)`,
  };
});
const notchStyle = computed(() => {
  const n = userNodes.value.length || 1;
  return { top: `${(Math.max(activeNodeG.value, 0) / n) * 100}%` };
});

/** Slot `k` as a unitless 0..1 fraction of the slot track.
 *
 *  Unitless, not a percentage: the track is `100% - 48px` (the chevron zones
 *  own the ends), and `<percentage> * <length>` is invalid CSS — only
 *  `<length> * <number>` is. jsdom quietly folds the bad form into something
 *  plausible, so this would have shipped looking fine in tests. */
function nodeTop(k: number): string {
  return String(slotFraction(k, visibleNodes.value.length));
}

// A jump is not just a scroll: the transcript changes height UNDER the
// animation. Long assistant messages mount folded, and Shiki highlights code
// asynchronously — so a landing computed at tap time can be hundreds of pixels
// stale by the time the smooth scroll finishes. Scroll, then re-measure and
// correct without animating a second time.
const JUMP_SETTLE_MS = 420; // past the browser's smooth-scroll animation
const JUMP_TOLERANCE_PX = 8;
// Where a jump puts the message: just under the top edge, not centred.
//
// Centring was wrong twice over. Practically, you jump to a question in order
// to read the answer, and centring spends the top half of the screen on the
// PREVIOUS turn. Mechanically, it also broke the highlight: "which node am I
// on" asks whether a message's top has passed the fold (top edge + slack), and
// a centred message sits ~45% down the viewport — far below it — so the rule
// attributed the position to the previous node and the dot you just pressed
// went dark the moment the scroll settled.
//
// Landing inside the slack keeps the answer to that question the message you
// actually asked for.
const JUMP_TOP_PADDING_PX = 12;
let jumpTimer: number | null = null;

/** How far `el` is from its landing position, in px (0 = landed). */
function alignOffset(el: HTMLElement): number | null {
  const scroller = scrollEl.value;
  if (!scroller) return null;
  const sRect = scroller.getBoundingClientRect();
  const eRect = el.getBoundingClientRect();
  return eRect.top - sRect.top - JUMP_TOP_PADDING_PX;
}

function alignElement(el: HTMLElement, smooth: boolean) {
  const scroller = scrollEl.value;
  const off = alignOffset(el);
  if (!scroller || off === null) return;
  const max = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
  const target = Math.max(0, Math.min(scroller.scrollTop + off, max));
  // jsdom (test env) doesn't implement scrollTo — fall back to scrollTop.
  if (typeof scroller.scrollTo === "function") {
    scroller.scrollTo({ top: target, behavior: smooth ? "smooth" : "auto" });
  } else {
    scroller.scrollTop = target;
  }
}

function cancelPendingJump() {
  if (jumpTimer !== null) {
    clearTimeout(jumpTimer);
    jumpTimer = null;
  }
  pendingJumpG = null;
}

/** Node index we're paging back to reach, or null. Survives across the
 *  history_page round-trips a deep jump needs. */
const awaitingNode = ref<number | null>(null);

function onNodeTap(node: RailNode, g: number, top: string) {
  haptic(8);
  flashHint(node.text, top);
  userScrolledUp.value = true; // we deliberately left the bottom
  cancelPendingJump();
  // The window does NOT move. Re-centring on the tapped dot meant pressing the
  // top dot slid it to the middle — the thing under your finger walked away,
  // which is the one thing a touch control may never do. Reaching messages
  // outside the window is the chevrons' job now, and only theirs.
  followSuppressed = true;

  if (node.pos < 0) {
    // Not paged in yet. Ask for the history that contains it; the watcher
    // below finishes the jump once it lands. Tapping an old message used to
    // do nothing at all here, which read as a dead dot.
    awaitingNode.value = node.i;
    emit("loadUntil", node.i);
    return;
  }
  jumpTo(node);
}

function jumpTo(node: RailNode) {
  const key = nodeKey(node);
  const el = key ? contentEl.value?.querySelector<HTMLElement>(`[data-mk="${key}"]`) : null;
  if (!el || !key) return;

  // Light the dot you pressed straight away. Waiting for the scroll to settle
  // makes a deliberate tap feel unacknowledged.
  //
  // `pendingJumpG` is deliberately NOT cleared when the scroll finishes: you
  // asked to be at this node, so this is where you are until you move
  // yourself. `cancelPendingJump()` on a real gesture (and on jump-to-bottom)
  // hands control back to the geometric rule. Clearing it on a timer instead
  // made the highlight depend on exactly where the scroll happened to land,
  // which is the kind of thing that is right in a test and wrong on a phone
  // whose content is still growing.
  pendingJumpG = userNodes.value.indexOf(node);
  activeNodeG.value = pendingJumpG;
  alignElement(el, true);

  jumpTimer = window.setTimeout(() => {
    jumpTimer = null;
    // The transcript changes height under the animation (folds, async
    // highlighting), so re-measure and correct without animating again.
    const again = contentEl.value?.querySelector<HTMLElement>(`[data-mk="${key}"]`);
    const off = again ? alignOffset(again) : null;
    if (again && off !== null && Math.abs(off) > JUMP_TOLERANCE_PX) {
      alignElement(again, false);
    }
  }, JUMP_SETTLE_MS);
}

// A deep jump needs one or more history pages first. Each arrival re-runs
// this: either the target is now loaded (jump, done) or there is still more
// to page back through (ask again).
watch(
  () => [props.offset, props.events.length] as const,
  async () => {
    const want = awaitingNode.value;
    if (want === null) return;
    const node = userNodes.value.find((n) => n.i === want);
    if (!node) return;
    if (node.pos < 0) {
      // Still above the loaded window. Only keep asking while the server says
      // there IS more — otherwise a node we can never reach would loop.
      if (props.canLoadOlder && !props.loadingOlder) emit("loadUntil", want);
      return;
    }
    awaitingNode.value = null;
    await nextTick();
    jumpTo(node);
  }
);

// Which node is "current" — see `lib/rail.ts` for the rule and why the ends
// are decided before any geometry. This half only measures.
/** Index into `userNodes` of the node currently under the reader, or -1. */
const activeNodeG = ref(-1);
let activeRaf: number | null = null;
// Set while the reader is at a node BECAUSE they tapped it. Held until they
// scroll themselves: measuring instead would strobe the highlight across every
// node the animation flies past, and then hand the answer to wherever the
// scroll happened to land.
let pendingJumpG: number | null = null;

function computeActiveNode(): number {
  const nodes = loadedNodes.value;
  if (!nodes.length) return -1;
  if (pendingJumpG !== null) return pendingJumpG;

  const scroller = scrollEl.value;
  const content = contentEl.value;
  const all = userNodes.value;
  const firstG = all.indexOf(nodes[0]);
  if (!scroller || !content) return firstG;

  const scrollerTop = scroller.getBoundingClientRect().top;
  const globals: number[] = [];
  const tops: number[] = [];
  for (const n of nodes) {
    const key = nodeKey(n);
    const el = key ? content.querySelector<HTMLElement>(`[data-mk="${key}"]`) : null;
    if (!el || !key) continue;
    globals.push(all.indexOf(n));
    tops.push(el.getBoundingClientRect().top - scrollerTop);
  }
  // `atTop` only when there is genuinely nothing above — with older pages still
  // unloaded, the topmost LOADED message is not the start of the session.
  const i = activeNodeIndex({
    tops,
    atTop: scroller.scrollTop <= 0 && !props.canLoadOlder,
    atBottom: nearBottom(),
  });
  return i >= 0 ? globals[i] : firstG;
}

function updateActiveNode() {
  if (activeRaf !== null) return;
  activeRaf = requestAnimationFrame(() => {
    activeRaf = null;
    activeNodeG.value = computeActiveNode();
  });
}

// The window follows the READER — never the finger. `followWindow` moves it the
// minimum needed to keep the active dot off the edge, so scrolling inside the
// window leaves the rail still and crossing its edge slides it one slot.
//
// Suppressed after any deliberate act (a tap, a chevron page) until the user
// scrolls the transcript themselves. Without the flag the rule fires when the
// jump animation lands and drags the window anyway — the same teleport, 300ms
// later and harder to explain.
let followSuppressed = false;
watch([activeNodeG, () => userNodes.value.length], ([g, count]) => {
  if (followSuppressed) return;
  windowStart.value = followWindow(windowStart.value, g, count);
});

/** Chevron: move the window, leave the transcript alone. */
function pageRail(dir: -1 | 1) {
  const next = pageWindow(clampWindowStart(windowStart.value), dir, userNodes.value.length);
  if (next === clampWindowStart(windowStart.value)) return;
  haptic(12);
  followSuppressed = true;
  windowStart.value = next;
}

/** The reader is at a node the window has been paged away from. The chevron
 *  pointing back at them says so — otherwise no dot is lit and the rail looks
 *  like it has lost track of where you are. */
const activeAbove = computed(
  () => activeNodeG.value >= 0 && activeNodeG.value < clampWindowStart(windowStart.value)
);
const activeBelow = computed(
  () =>
    activeNodeG.value >= 0 &&
    activeNodeG.value >= clampWindowStart(windowStart.value) + RAIL_WINDOW
);

function scrollToBottom(smooth = true) {
  const el = scrollEl.value;
  if (!el) return;
  // Going to the bottom supersedes any jump still settling, and is itself a
  // deliberate "put me back with the conversation" — so the window follows again.
  cancelPendingJump();
  followSuppressed = false;
  // jsdom (test env) doesn't implement scrollTo — fall back to scrollTop.
  if (typeof el.scrollTo === "function") {
    el.scrollTo({ top: el.scrollHeight, behavior: smooth ? "smooth" : "auto" });
  } else {
    el.scrollTop = el.scrollHeight;
  }
  userScrolledUp.value = false;
  newCount.value = 0;
}

/** The ↓-new button. Deliberate, so it also gives up a remembered position —
 *  unlike the reflow-driven `scrollToBottom` calls, which must not. */
function onJumpToBottom() {
  restoreAnchor = null;
  scrollToBottom();
}

function nearBottom(): boolean {
  const el = scrollEl.value;
  if (!el) return true;
  return el.scrollHeight - el.scrollTop - el.clientHeight < 60;
}

// ---- remembered reading position -----------------------------------------
// See lib/scrollMemory.ts for why the anchor is a message and not a scrollTop.
//
// How long we keep correcting the landing AFTER it first lands. The same
// problem the jump rail has, one order of magnitude worse: a whole
// transcript's markdown and code highlighting resolve after the first paint,
// so the content ABOVE the anchor keeps changing height for a beat and one
// align lands short.
//
// Measured from the first successful align and NOT from the switch, which is
// the version that shipped and did nothing. A switch does not deliver the new
// transcript — the socket is torn down, reconnected, and the history frame
// comes back over the tunnel — so on anything but an already-resident session
// the window had expired before there was a single row to anchor to. Pending
// costs one querySelector per frame that changes the content; expiring early
// costs the whole feature.
const RESTORE_SETTLE_MS = 1500;
/**
 * How many pages of older history a restore may ask for.
 *
 * The server ships the last 400 events on connect, and a switch tears the
 * socket down — so read past that mark and the message you were on is simply
 * not in what comes back. This was the whole failure: the position was
 * remembered correctly, the row to put it against did not exist. Measured on a
 * real transcript, parked at scrollTop 1086 in a paged-back view, returning
 * landed at 9393 (the bottom) with 316 rows down to 210.
 *
 * Bounded because each page is a round trip over the tunnel, and an anchor
 * that no longer exists at all — a compaction, a purge — must not walk the
 * whole transcript looking for it. It also stops the moment the server says
 * there is nothing older.
 */
const RESTORE_MAX_PAGES = 8;
let restoreAnchor: ScrollAnchor | null = null;
let restoreLandedAt = 0;
let restorePagesLeft = 0;

/** Where the reader is, as the message under the top edge. */
function captureAnchor(): ScrollAnchor | null {
  const scroller = scrollEl.value;
  const content = contentEl.value;
  if (!scroller || !content) return null;
  if (nearBottom()) return { ts: null, delta: 0 };
  const top = scroller.getBoundingClientRect().top;
  // `[data-mts]` only: a row without a timestamp cannot be found again, so it
  // is not an anchor — the next one down is.
  const rowEls = content.querySelectorAll<HTMLElement>("[data-mts]");
  for (const el of rowEls) {
    const rect = el.getBoundingClientRect();
    // The first row whose bottom is still on screen is the one being read.
    // Its top is usually ABOVE the edge (you are mid-message), so `delta` is
    // negative — that is the part worth keeping, or you land re-reading.
    if (rect.bottom > top) {
      const ts = el.dataset.mts;
      if (ts) return { ts, delta: rect.top - top };
    }
  }
  return null;
}

function alignToAnchor(el: HTMLElement, delta: number) {
  const scroller = scrollEl.value;
  if (!scroller) return;
  const off = el.getBoundingClientRect().top - scroller.getBoundingClientRect().top - delta;
  const max = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
  const target = Math.max(0, Math.min(scroller.scrollTop + off, max));
  // `behavior: "auto"`, explicitly. `.stream` sets `scroll-behavior: smooth`,
  // and that applies to a plain `scrollTop =` too — so the correction would
  // animate, and every re-measure during the animation would read a position
  // that is still moving and correct against it. jsdom has no scrollTo.
  if (typeof scroller.scrollTo === "function") {
    scroller.scrollTo({ top: target, behavior: "auto" });
  } else {
    scroller.scrollTop = target;
  }
}

/** Put the reader back. Returns true once there was something to put back to. */
function tryRestoreScroll(): boolean {
  const anchor = restoreAnchor;
  if (!anchor) return false;
  if (restoreLandedAt && performance.now() - restoreLandedAt > RESTORE_SETTLE_MS) {
    restoreAnchor = null;
    return false;
  }
  if (anchor.ts === null) {
    // Left at the bottom: stay pinned and keep following, which is what the
    // default behaviour already does. Nothing to correct afterwards.
    userScrolledUp.value = false;
    newCount.value = 0;
    restoreAnchor = null;
    scrollToBottom(false);
    return true;
  }
  const el = contentEl.value?.querySelector<HTMLElement>(
    `[data-mts=${JSON.stringify(anchor.ts)}]`,
  );
  if (!el) {
    // Not in the window. Either the transcript hasn't arrived yet — keep
    // waiting, the caller pins to the bottom meanwhile — or the place you were
    // reading is older than the 400-event tail a reconnect ships, in which
    // case it only exists if we ask for it. Same request the jump rail makes
    // for a dot it cannot reach.
    if (props.canLoadOlder && !props.loadingOlder && restorePagesLeft > 0) {
      restorePagesLeft -= 1;
      emit("loadOlder");
    }
    return false;
  }
  // Say so explicitly: everything downstream reads this as "do not yank me to
  // the newest message", including the ResizeObserver that fires as the
  // highlighting lands.
  userScrolledUp.value = true;
  newCount.value = 0;
  if (!restoreLandedAt) restoreLandedAt = performance.now();
  alignToAnchor(el, anchor.delta);
  updateActiveNode();
  return true;
}

// A switch, not new messages. `props.events` has already been replaced by the
// time this runs, but the DOM has not — a `pre`-flush watcher still measures
// the session being LEFT, which is the only moment its position exists.
watch(
  () => props.sessionKey,
  (next, prev) => {
    if (prev) {
      const anchor = captureAnchor();
      if (anchor) rememberScroll(prev, anchor);
    }
    cancelPendingJump();
    awaitingNode.value = null;
    restoreAnchor = next ? recallScroll(next) : null;
    restoreLandedAt = 0;
    restorePagesLeft = RESTORE_MAX_PAGES;
    // A switch is not a prepend, and the heuristic below cannot tell: it asks
    // whether the FIRST row changed while the count grew, which is exactly
    // what opening a longer session looks like. It would then "anchor" the
    // viewport by the height difference between two unrelated transcripts and
    // `return` — before the restore, which is why the restore never ran for
    // anything but a session with fewer messages than the one you left.
    prevFirstKey = null;
    // A fresh session starts at its newest message; the anchor, if any, moves
    // it from there. Carrying the previous session's scrolled-up state over is
    // how an unread session opened showing "12 new" instead of the messages.
    userScrolledUp.value = false;
    newCount.value = 0;
    // Land here rather than waiting for the events watcher below: that one
    // fires on a CHANGE of `events.length`, and two sessions can perfectly
    // well have the same number of events — in which case nothing at all
    // would move, restore or pin.
    nextTick(() => {
      if (!tryRestoreScroll()) scrollToBottom(false);
      updateActiveNode();
    });
  },
);

// `scroll` events fire for BOTH user gestures and reflow (async markdown/Shiki
// growth keeps scrollTop fixed while scrollHeight jumps, which looks like a
// scroll-up). Using them to UNPIN stranded the view mid-transcript on load. So:
// - scroll only ever RE-PINS (when the user lands back at the bottom).
// - only a real gesture (wheel / touch drag) UNPINS.
function onScroll() {
  if (nearBottom()) {
    userScrolledUp.value = false;
    newCount.value = 0;
  }
  updateActiveNode();
}
function onUserScroll() {
  // A real gesture outranks a jump — it both cancels the pending landing
  // correction (yanking the transcript out of the user's hands) and hands the
  // highlight back to the geometric rule.
  const wasPinned = pendingJumpG !== null;
  cancelPendingJump();
  // Same rule for the restored position: once you have moved yourself, no
  // later reflow may move you back.
  restoreAnchor = null;
  followSuppressed = false;
  if (wasPinned) updateActiveNode();
  if (!nearBottom()) userScrolledUp.value = true;
}

// Auto-scroll on new events unless user has scrolled up. Also anchors the
// viewport across an older-history PREPEND (load-earlier), so the content the
// user is reading doesn't jump when older messages are spliced in above.
let prevFirstKey: string | null = null;
watch(
  () => props.events.length,
  async (n, o) => {
    const el = scrollEl.value;
    const beforeH = el?.scrollHeight ?? 0;
    const beforeTop = el?.scrollTop ?? 0;
    const firstKeyBefore = prevFirstKey;
    await nextTick();
    const firstKeyNow = rows.value[0]?.key ?? null;
    prevFirstKey = firstKeyNow;
    // Before the prepend anchor, not after it. A restore in progress is
    // PAGING BACK on purpose — it asked for this history precisely to find
    // the message it wants — so "keep the same content under the user's eyes"
    // is the wrong instinct and, worse, `return`s before the restore runs. A
    // switch also delivers the new session's transcript through this same
    // watcher, so this is where a remembered position lands at all.
    if (tryRestoreScroll()) return;
    const prepended =
      firstKeyBefore !== null && firstKeyNow !== firstKeyBefore && n > (o ?? 0);
    if (prepended && el) {
      // Keep the same content under the user's eyes: shift scrollTop by the
      // height that was inserted above the viewport.
      el.scrollTop = beforeTop + (el.scrollHeight - beforeH);
      updateActiveNode();
      return;
    }
    if (props.forcePin || !userScrolledUp.value) {
      scrollToBottom();
    } else {
      newCount.value += Math.max(0, n - (o ?? 0));
    }
    updateActiveNode();
  }
);

// Keep pinned to the bottom while the content GROWS — markdown + Shiki render
// asynchronously, so the height when history first lands is smaller than the
// final height; a one-shot scrollToBottom would then land mid-transcript. The
// observer re-snaps on every growth until the user deliberately scrolls up.
let ro: ResizeObserver | null = null;
let roRaf: number | null = null;
onMounted(() => {
  // Warm Shiki (WASM + grammars) so the first assistant code block renders
  // without a highlight-then-repaint flash.
  preloadHighlighter();
  prevFirstKey = rows.value[0]?.key ?? null;
  // A remounted stream (returning from a subagent screen, a re-entered route)
  // is a switch too — the watcher above never fires for the initial value.
  restoreAnchor = recallScroll(props.sessionKey);
  restoreLandedAt = 0;
  restorePagesLeft = RESTORE_MAX_PAGES;
  nextTick(() => {
    if (!tryRestoreScroll()) scrollToBottom(false);
    updateActiveNode();
  });
  if (contentEl.value && "ResizeObserver" in window) {
    // Coalesce growth callbacks: a batch history load grows the content dozens
    // of times as each bubble's markdown/shiki resolves async — without this,
    // every growth fired its own scrollToBottom, a layout-thrash storm. One rAF
    // snap per frame is enough to stay pinned.
    ro = new ResizeObserver(() => {
      if (roRaf !== null) return;
      roRaf = requestAnimationFrame(() => {
        roRaf = null;
        // The same growth that pulls a pinned view back to the bottom pushes a
        // restored one off its anchor, so both corrections belong here.
        if (tryRestoreScroll()) return;
        if (props.forcePin || !userScrolledUp.value) scrollToBottom(false);
      });
    });
    ro.observe(contentEl.value);
  }
});
onBeforeUnmount(() => {
  // The last chance to record where the reader was — the watcher only fires on
  // a switch, and leaving the view entirely is not one.
  if (props.sessionKey) {
    const anchor = captureAnchor();
    if (anchor) rememberScroll(props.sessionKey, anchor);
  }
  ro?.disconnect();
  ro = null;
  if (roRaf !== null) {
    cancelAnimationFrame(roRaf);
    roRaf = null;
  }
  if (activeRaf !== null) {
    cancelAnimationFrame(activeRaf);
    activeRaf = null;
  }
  if (hintTimer !== null) {
    clearTimeout(hintTimer);
    hintTimer = null;
  }
  cancelPendingJump();
});
</script>

<template>
  <div class="stream-wrap">
    <div
      ref="scrollEl"
      class="stream"
      @scroll="onScroll"
      @wheel.passive="onUserScroll"
      @touchmove.passive="onUserScroll"
    >
      <div ref="contentEl" class="stream-content">
        <!-- With rows on screen this is a thin hint above them; with none it
             is the whole view, so centre it instead of pinning a 16px spinner
             to the top-left corner of an empty page. -->
        <div v-if="loading" class="loading-hint" :class="{ 'loading-full': !rows.length }">
          <van-loading :size="rows.length ? 16 : 22" />
          <span>{{ rows.length ? "Loading history..." : "Loading messages…" }}</span>
        </div>
        <button
          v-if="canLoadOlder && !loading"
          type="button"
          class="load-older"
          :disabled="loadingOlder"
          @click="emit('loadOlder')"
        >
          <van-loading v-if="loadingOlder" size="14" />
          <span v-else>↑ Load earlier messages</span>
        </button>
        <template v-for="row in rows" :key="row.key">
          <MessageBubble
            v-if="row.kind === 'bubble'"
            :data-mk="row.key"
            :data-mts="row.ts"
            :role="row.role"
            :text="row.text"
            :ts="row.ts"
            :level="row.level"
            :is-latest="row.key === latestAssistantKey"
            @preview-file="emit('previewFile', $event)"
          />
          <ToolUseBubble
            v-else
            :data-mk="row.key"
            :data-mts="row.ts"
            :tool="row.tool"
            :tool-id="row.toolId"
            :input="row.input"
            :ts="row.ts"
            :result="row.result"
            :subagent="row.subagent"
            @open-subagent="emit('openSubagent', $event)"
          />
        </template>
        <div v-if="isThinking && !loading" class="thinking">
          <span class="dot" /><span class="dot" /><span class="dot" />
          <span class="tlabel">Thinking…</span>
        </div>
        <div v-if="!loading && rows.length === 0" class="empty-hint">
          No messages yet.
        </div>
      </div>
    </div>
    <!-- Right-edge navigator: a fixed-size WINDOW over the messages I typed,
         evenly spaced. Tapping re-centres the window on that message, so
         repeated taps on the end dot walk through a long session. -->
    <nav
      v-if="userNodes.length > 1"
      class="msg-rail"
      :aria-label="`Jump to my messages (${visibleNodes.length} of ${userNodes.length} shown)`"
    >
      <!-- Where you are in the WHOLE session, in 2px. Track = every message,
           thumb = the ones reachable as dots right now, notch = you. Ordinal,
           not pixel-mapped: content height changes async under us. -->
      <span v-if="windowed" class="rail-bar" aria-hidden="true">
        <span class="rail-bar-thumb" :style="thumbStyle" />
        <span class="rail-bar-notch" :style="notchStyle" />
      </span>

      <!-- The window-mover. Moving the window is its ONLY job — it never
           scrolls the transcript, just as a dot never moves the window. -->
      <template v-if="windowed">
        <button
          type="button"
          class="rail-page rail-page-up"
          :class="{ 'points-at-active': activeAbove }"
          :disabled="!hasOlderOffscreen"
          :aria-disabled="!hasOlderOffscreen"
          aria-label="Show older messages on the rail"
          @click="pageRail(-1)"
        >
          <span class="rail-chev rail-chev-up" />
        </button>
        <button
          type="button"
          class="rail-page rail-page-down"
          :class="{ 'points-at-active': activeBelow }"
          :disabled="!hasNewerOffscreen"
          :aria-disabled="!hasNewerOffscreen"
          aria-label="Show newer messages on the rail"
          @click="pageRail(1)"
        >
          <span class="rail-chev rail-chev-down" />
        </button>
      </template>
      <button
        v-for="({ node: n, g }, k) in visibleNodes"
        :key="n.i"
        type="button"
        class="rail-node"
        :class="{
          active: g === activeNodeG,
          pending: awaitingNode === n.i,
        }"
        :style="{ top: `calc(24px + (100% - 48px) * ${nodeTop(k)})` }"
        :aria-label="`Jump to my message ${g + 1} of ${userNodes.length}`"
        @click="onNodeTap(n, g, nodeTop(k))"
      >
        <span class="rail-dot" />
      </button>
      <transition name="hint-fade">
        <span v-if="railHint" class="rail-hint" :style="{ top: railHint.top }">
          {{ railHint.text }}
        </span>
      </transition>
    </nav>
    <button
      v-if="showJumpButton"
      class="jump-btn"
      type="button"
      @click="onJumpToBottom"
    >
      ↓ {{ newCount > 0 ? `${newCount} new` : "New messages" }}
    </button>
  </div>
</template>

<style scoped>
.stream-wrap {
  position: relative;
  flex: 1;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.stream {
  flex: 1;
  overflow-y: auto;
  padding: 8px 0 16px;
  scroll-behavior: smooth;
  background: var(--bg);
}
.loading-hint,
.empty-hint {
  padding: 16px;
  text-align: center;
  color: var(--text-faint);
  font-size: 14px;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
}
/* Nothing behind it — give the spinner the page instead of the top edge. */
.loading-full {
  flex-direction: column;
  gap: 12px;
  min-height: 45vh;
}
.load-older {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  margin: 8px auto 4px;
  padding: 5px 16px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-soft);
  background: var(--surface-1);
  border: 1px solid var(--outline-soft);
  border-radius: var(--radius-pill);
  cursor: pointer;
}
.load-older:disabled {
  opacity: 0.6;
}
.thinking {
  display: flex;
  align-items: center;
  gap: 5px;
  padding: 8px 16px;
}
.thinking .dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--text-faint);
  animation: think 1.2s infinite ease-in-out;
}
.thinking .dot:nth-child(2) {
  animation-delay: 0.2s;
}
.thinking .dot:nth-child(3) {
  animation-delay: 0.4s;
}
.thinking .tlabel {
  margin-left: 6px;
  font-size: 13px;
  color: var(--text-soft);
}
@keyframes think {
  0%,
  60%,
  100% {
    opacity: 0.3;
  }
  30% {
    opacity: 1;
  }
}
.jump-btn {
  position: absolute;
  right: 12px;
  bottom: 12px;
  padding: 7px 14px;
  border-radius: var(--radius-pill);
  background: var(--primary);
  color: #fff;
  border: none;
  font-size: 12px;
  font-weight: 600;
  box-shadow: var(--shadow-fab);
  cursor: pointer;
}
/* Right-edge navigator rail: a thin vertical line with one dot per message I
   sent. Dots are distributed evenly top→bottom (a discrete timeline). */
/* Internal columns of the 20px strip, x from its left edge:
     0–4   gutter
     4–6   session bar   (whole session)
     6–11  gap
     11–13 dot hairline  (dot centre x = 12)
     13–20 gutter                                          */
.msg-rail {
  position: absolute;
  right: 4px;
  top: 14px;
  bottom: 84px; /* clear the composer + ↓-new button */
  width: 20px;
  z-index: 5;
  pointer-events: none; /* only the dots and chevrons are interactive */
}
.msg-rail::before {
  content: "";
  position: absolute;
  top: 24px; /* the chevron zones own the ends */
  bottom: 24px;
  left: 11px;
  width: 2px;
  background: var(--outline-soft);
  border-radius: 1px;
}
/* ── session bar: the whole conversation, in 2px ────────────────────────── */
.rail-bar {
  position: absolute;
  top: 0;
  bottom: 0;
  left: 4px;
  width: 2px;
  border-radius: 1px;
  background: var(--outline-soft);
  opacity: 0.35;
}
.rail-bar-thumb {
  position: absolute;
  left: 0;
  width: 2px;
  border-radius: 1px;
  background: var(--primary);
  opacity: 0.4;
  transition: top 0.2s cubic-bezier(0.2, 0, 0, 1), height 0.2s ease;
}
/* Overhangs the track 1px each side so the reader reads as a mark ON the
   session, not another segment of it. */
.rail-bar-notch {
  position: absolute;
  left: -1px;
  width: 4px;
  height: 3px;
  border-radius: 1.5px;
  background: var(--primary);
  opacity: 0.9;
  transition: top 0.2s cubic-bezier(0.2, 0, 0, 1);
}
/* The button is a generous 22px touch target (dots would be impossible to hit
   at their 8px visual size); the visible dot lives in an inner span. */
.rail-node {
  position: absolute;
  left: 12px;
  width: 22px;
  height: 22px;
  padding: 0;
  border: none;
  background: transparent;
  transform: translate(-50%, -50%);
  display: grid;
  place-items: center;
  cursor: pointer;
  pointer-events: auto;
}
.rail-dot {
  width: 8px;
  height: 8px;
  border: 1.5px solid var(--bg);
  border-radius: 50%;
  background: var(--outline);
  transition: background 0.15s, transform 0.15s;
}
.rail-node:active .rail-dot {
  background: var(--text-soft);
}
.rail-node.active .rail-dot {
  background: var(--primary);
  transform: scale(1.6);
}
/* ── the window-mover ───────────────────────────────────────────────────────
   A 32px target in a 24px zone at each end of the strip. Tapping moves the
   RAIL and nothing else; the transcript stays exactly where it is. This is the
   half of the old tap behaviour that was worth keeping — separated out, so no
   single gesture moves two things in two different frames of reference. */
.rail-page {
  position: absolute;
  left: 12px;
  width: 32px;
  height: 32px;
  padding: 0;
  border: none;
  background: transparent;
  transform: translate(-50%, -50%);
  display: grid;
  place-items: center;
  cursor: pointer;
  pointer-events: auto;
  color: var(--text-faint);
  opacity: 0.55;
  transition: opacity 0.16s ease, transform 0.16s cubic-bezier(0.2, 0, 0, 1);
}
.rail-page-up {
  top: 12px;
}
.rail-page-down {
  bottom: 12px;
  transform: translate(-50%, 50%);
}
.rail-page:active:not(:disabled) {
  opacity: 1;
}
.rail-page:disabled {
  opacity: 0.25;
  cursor: default;
}
/* The reader is at a message the window has been paged away from. No dot in
   the column is active in that state, so without this the rail looks like it
   has lost track of where you are. */
.rail-page.points-at-active::after {
  content: "";
  position: absolute;
  width: 3px;
  height: 3px;
  border-radius: 50%;
  background: var(--primary);
  opacity: 0.9;
}
.rail-page-up.points-at-active::after {
  bottom: 2px;
}
.rail-page-down.points-at-active::after {
  top: 2px;
}
.rail-chev {
  width: 6px;
  height: 6px;
  border-right: 1.5px solid currentColor;
  border-bottom: 1.5px solid currentColor;
}
.rail-chev-up {
  transform: rotate(-135deg) translate(-1px, -1px);
}
.rail-chev-down {
  transform: rotate(45deg) translate(-1px, -1px);
}
/* Paging older history in to reach this one. Without a sign, a deep jump reads
   as a dead dot for however long the round-trips take. */
.rail-node.pending .rail-dot {
  background: var(--primary);
  animation: rail-pulse 0.9s ease-in-out infinite;
}
@keyframes rail-pulse {
  0%, 100% { transform: scale(1); opacity: 0.55; }
  50% { transform: scale(1.6); opacity: 1; }
}
/* Floating one-line preview shown when a node is tapped (touch has no title=). */
.rail-hint {
  position: absolute;
  right: 26px;
  transform: translateY(-50%);
  max-width: 62vw;
  padding: 5px 10px;
  font-size: 12px;
  line-height: 1.3;
  color: var(--text);
  background: var(--surface-1);
  border: 1px solid var(--outline-soft);
  border-radius: var(--radius-sm);
  box-shadow: 0 2px 10px rgba(42, 33, 24, 0.14);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  pointer-events: none;
}
.hint-fade-enter-active,
.hint-fade-leave-active {
  transition: opacity 0.18s, transform 0.18s;
}
.hint-fade-enter-from,
.hint-fade-leave-to {
  opacity: 0;
  transform: translateY(-50%) translateX(6px);
}
</style>

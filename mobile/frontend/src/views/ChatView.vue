<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { showToast, showConfirmDialog } from "vant";
import MessageStream from "@/components/message-stream/MessageStream.vue";
import MessageInput from "@/components/message-stream/MessageInput.vue";
import AcpConversationPanel from "@/components/AcpConversationPanel.vue";
import TuiSessionCard from "@/components/TuiSessionCard.vue";
import ChoicePanel from "@/components/ChoicePanel.vue";
import SessionChangesSheet from "@/components/SessionChangesSheet.vue";
import FilePreviewOverlay from "@/components/FilePreviewOverlay.vue";
import {
  sessionsApi,
  supportsStructuredMessages,
  type SessionRow,
} from "@/api/sessions";
import { useSessionMessageSocket, type ChatWebSocket } from "@/api/ws";
import { useChatStore } from "@/stores/chat";
import { useSessionsStore } from "@/stores/sessions";
import { useNotificationsStore } from "@/stores/notifications";
import { useUiStore, haptic } from "@/stores/ui";
import { displaySessionTitle } from "@/lib/sessionTitle";
import {
  detectPendingChoice,
  pendingChoiceFromServer,
  multiSelectKeys,
  submitAnswersKeys,
  type ChoiceOption,
} from "@/lib/pendingChoice";

// Immersive, chat-first session view. The session id comes from the route and
// ONLY from the route — `/` resolves the remembered session in the router
// guard before this view ever mounts. Session switching happens in the drawer
// (☰), not a route stack.
const route = useRoute();
const router = useRouter();
const chat = useChatStore();
const sessionsStore = useSessionsStore();
const notifStore = useNotificationsStore();
const ui = useUiStore();

const sid = computed(() => (route.params.sid as string | undefined) || "");

// The row is READ from the store, never held here. A local ref was
// last-write-wins across every in-flight `/api/sessions/{sid}`, so a slow GET
// for the session you just left would overwrite the one you just opened — see
// the comment on `byId` in stores/sessions.ts.
const session = computed<SessionRow | null>(
  () => sessionsStore.byId[sid.value] ?? null
);
const loadingMeta = ref(false);
const fullSessionTitle = computed(
  () => session.value?.title?.trim() || (sid.value ? sid.value.slice(0, 8) : "No session"),
);
const visibleSessionTitle = computed(() =>
  displaySessionTitle(session.value, fullSessionTitle.value),
);
const stopping = ref(false);
const interrupting = ref(false);
// Composer component ref — used to restore the draft if a fire-and-forget send
// later fails (see onSend).
const composerRef = ref<{ restore: (t: string) => void } | null>(null);
const wsConnected = ref(false);
const reconnectAttempt = ref(0);
const permanentClose = ref(false);
const waiting = ref(false);
const emptySession = ref(false);
let socket: ChatWebSocket | null = null;

// True from a session switch until that session's transcript actually shows
// up. The meta GET resolving and the transcript arriving are two different
// round trips, and in the gap between them MessageStream saw `loading=false,
// rows=[]` and printed "No messages yet." over a session with plenty — the
// switch looked broken for a beat, then messages popped in.
const hydrating = ref(false);
// A socket that connects and then says nothing must not spin forever.
const HYDRATE_CAP_MS = 15_000;
let hydrateTimer: number | null = null;

function stopHydrate() {
  hydrating.value = false;
  if (hydrateTimer !== null) {
    clearTimeout(hydrateTimer);
    hydrateTimer = null;
  }
}

function beginHydrate() {
  stopHydrate();
  // Coming back to a session we already hold messages for: render them at
  // once. Switching back and forth is most of what switching feels like, and
  // a spinner over content we already have is pure noise.
  if ((chat.transcripts[sid.value]?.length ?? 0) > 0) return;
  hydrating.value = true;
  hydrateTimer = window.setTimeout(stopHydrate, HYDRATE_CAP_MS);
}

const agent = computed(() => session.value?.agent ?? "claude");
const isAcp = computed(() => session.value?.runtime?.control === "acp");
const nativeHistory = computed(() => !!session.value?.native_history);
const asChat = computed(() => !isAcp.value && supportsStructuredMessages(session.value));
const transcript = computed(() => chat.transcripts[sid.value] ?? []);

// ---- subagents ----
// Live state for the session's subagents, and the persistent chip that keeps a
// long-running one visible after its card has scrolled away. A 78-minute p90
// means the card you launched it from is long gone by the time you wonder
// whether it is still going.
const subagents = computed(() => chat.subagents[sid.value] ?? {});
const runningAgents = computed(() =>
  Object.values(subagents.value)
    .filter((a) => a.status === "running")
    // Oldest first: the one you are most likely waiting on.
    .sort((a, b) => (a.started < b.started ? -1 : 1)),
);
// A finished agent's card carries its own outcome, so the chip is strictly
// about what is still in flight and disappears the moment nothing is.
const chipAgents = computed(() => runningAgents.value.slice(0, 2));
const chipOverflow = computed(() =>
  Math.max(0, runningAgents.value.length - chipAgents.value.length),
);

const agentClock = ref(Date.now());
let agentTimer: ReturnType<typeof setInterval> | null = null;
watch(
  () => runningAgents.value.length > 0,
  (any) => {
    if (agentTimer !== null) {
      clearInterval(agentTimer);
      agentTimer = null;
    }
    if (!any) return;
    agentClock.value = Date.now();
    agentTimer = setInterval(() => (agentClock.value = Date.now()), 1000);
  },
  { immediate: true },
);
onBeforeUnmount(() => {
  if (agentTimer !== null) clearInterval(agentTimer);
});

function chipElapsed(startedIso: string): string {
  const started = Date.parse(startedIso);
  if (!Number.isFinite(started)) return "";
  const total = Math.max(0, Math.round((agentClock.value - started) / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const sec = total % 60;
  return h > 0
    ? `${h}h${String(m).padStart(2, "0")}m`
    : `${m}:${String(sec).padStart(2, "0")}`;
}

function openSubagent(agentId: string) {
  haptic();
  router.push(`/s/${sid.value}/a/${agentId}`);
}

// The user's most recent sent message — offered in the composer for one-tap
// edit-and-resend. Skips `injected` records for the same reason the jump rail
// does: they carry role "user" without being the user's words, so without the
// check the composer offers to "resend" a skill preamble or the Esc-interrupt
// marker. Same flag, same rule — see UserMessageEvent.injected.
const lastUserText = computed(() => {
  const t = transcript.value;
  for (let i = t.length - 1; i >= 0; i--) {
    const ev = t[i] as { type: string; text: string; injected?: boolean };
    if (ev.type === "user_message" && !ev.injected) return ev.text;
  }
  return "";
});

// ---- lazy older-history paging ----
const loadingOlder = ref(false);
const canLoadOlder = computed(() => chat.canLoadOlder(sid.value));
function onLoadOlder() {
  if (loadingOlder.value || !socket) return;
  // Don't fire into a dead/reconnecting socket — the request would be dropped
  // and the button would just spin for the 8s safety timeout.
  if (!socket.isOpen) {
    showToast({ message: "Reconnecting — try again in a moment", duration: 1200 });
    return;
  }
  const before = chat.historyMeta[sid.value]?.offset ?? 0;
  if (before <= 0) return;
  loadingOlder.value = true;
  socket.send({ type: "load_history", before });
  // Safety: never wedge the button if the page frame is lost on a flaky tunnel.
  window.setTimeout(() => (loadingOlder.value = false), 8000);
}

// The jump rail spans the whole session, so tapping a dot can land on a message
// that hasn't been paged in. Same request as the button — MessageStream keeps
// asking as each page arrives until its target is loaded, then scrolls.
function onLoadUntil(_index: number) {
  onLoadOlder();
}

// Whole-session index for the rail + the pagination cursor it reads against.
const railNodes = computed(() => chat.railNodes(sid.value));
const railTotal = computed(() => chat.railTotal(sid.value));
const railOffset = computed(() => chat.historyMeta[sid.value]?.offset ?? 0);
const TERMINAL_CODES = new Set([4401, 4404, 4500]);

const isRunning = computed(() => session.value?.status === "running");
// Any status where the PTY is still live (sendable) — so the header dot reads
// "alive" for waiting_input/idle too, not just while a turn is executing.
const isLive = computed(() =>
  ["starting", "running", "idle", "waiting_input", "waiting_auth"].includes(
    session.value?.status ?? ""
  )
);
const statusLabel = computed(() => ({
  starting: "Starting", running: "Running", idle: "Ready",
  waiting_input: "Waiting for answer", waiting_auth: "Waiting for approval",
  exited: "Exited", ended: "Ended", crashed: "Failed",
}[session.value?.status ?? ""] || "…"));
// A running session with a live current_tool answers "what is it doing?" at a
// glance — the single most useful thing on a phone.
const currentTool = computed(() => session.value?.current_tool || "");

// ---- interactive-choice panel ----
// When claude is blocked on a picker whose options we can render (AskUserQuestion
// / plan approval), surface tappable buttons that write the raw key sequence to
// the PTY. Options come from the JSONL tool_use; the "manual" row is a hedge for
// calibrating the picker's keystrokes (arrow vs number) against a live prompt.
// Use transcript inference only for older servers without a picker snapshot.
const pendingChoice = computed(() => {
  const fromServer = chat.serverChoice[sid.value];
  // Codex pending requests and the question cursor are authoritative server
  // state, including explicit mobile answers; history is not an answer ledger.
  if (session.value?.agent === "codex") return pendingChoiceFromServer(fromServer);
  if (fromServer === undefined) return detectPendingChoice(transcript.value);
  // A desktop answer can clear the server's picker before the transcript
  // records its result. Never resurrect that picker from the old tool call.
  if (fromServer === null) return null;
  // The transcript can also record the answer before the hook clears the
  // server's picker. Match its id without falling back to older questions.
  const settled =
    fromServer.tool_id &&
    transcript.value.some(
      (e) => e.type === "tool_use_result" && e.tool_id === fromServer.tool_id && e.pending_resolved !== false
    );
  return settled ? null : pendingChoiceFromServer(fromServer);
});
const choosing = ref(false);

// Client-side state machine mirroring the real AskUserQuestion TUI. A single
// tool_use can bundle several sub-questions the CLI walks through one screen at
// a time, and after the LAST question it shows a "✔ Submit" review screen that
// needs one more Enter. The transcript emits NOTHING between sub-questions (the
// lone tool_use_result lands only after that final Submit), so we drive the
// whole sequence off a local step cursor:
//   step in [0, steps.length)  → answering that sub-question
//   step === steps.length      → the Submit review screen (multi-question only)
//   step  >  steps.length      → answers sent, waiting for tool_use_result
// Reset on a NEW tool call (keyed on toolId) so a fresh prompt starts at Q1 and
// a WS replay of the same call doesn't rewind a half-answered picker.
const choiceStep = ref(0);
const submitted = ref(false);
// Ticked rows for the current multi-select question (UI-only until confirmed).
const multiSel = ref<number[]>([]);
watch(
  () => pendingChoice.value?.toolId,
  () => {
    choiceStep.value = pendingChoice.value?.initialStep ?? 0;
    submitted.value = false;
    multiSel.value = [];
  }
);
watch(() => pendingChoice.value?.initialStep, (step) => {
  if (pendingChoice.value?.kind === "codex" && step !== undefined) choiceStep.value = step;
});
// A fresh sub-question starts with nothing ticked.
watch(choiceStep, () => {
  multiSel.value = [];
});

const currentStep = computed(() => {
  const pc = pendingChoice.value;
  if (!pc) return null;
  return pc.steps[choiceStep.value] ?? null;
});
// answer → a question is on screen; submit → the review/Submit screen; else the
// answers are in flight and we wait for pendingChoice to clear.
const choicePhase = computed<"answer" | "submit" | "submitting">(() => {
  const pc = pendingChoice.value;
  if (!pc) return "submitting";
  if (choiceStep.value < pc.steps.length) return "answer";
  // Only a MULTI-question prompt has the trailing Submit screen; a single
  // question submits on the pick itself.
  if (pc.kind !== "codex" && pc.steps.length > 1 && !submitted.value) return "submit";
  return "submitting";
});
// "2 / 3" progress hint, blank for single-question prompts.
const choiceProgress = computed(() => {
  const pc = pendingChoice.value;
  if (!pc || pc.steps.length <= 1) return "";
  const shown = Math.min(choiceStep.value + 1, pc.steps.length);
  return `${shown} / ${pc.steps.length}`;
});

function advanceStep() {
  const pc = pendingChoice.value;
  if (pc && choiceStep.value <= pc.steps.length) choiceStep.value += 1;
}

// Single-select pick: Enter selects the row AND auto-advances the CLI to the
// next question (or the Submit screen for the last one).
async function pickOption(opt: ChoiceOption) {
  if (choosing.value) return;
  choosing.value = true;
  haptic();
  try {
    const pc = pendingChoice.value;
    if (pc?.kind === "codex") {
      const requestSid = sid.value;
      const response = await sessionsApi.answerChoice(requestSid, pc.toolId, choiceStep.value, opt.keys, true);
      chat.serverChoice[requestSid] = response.pending_choice ?? null;
    } else {
      await sessionsApi.sendKeys(sid.value, opt.keys);
      advanceStep();
    }
  } catch {
    showToast({ message: "Send failed", type: "fail" });
  } finally {
    choosing.value = false;
  }
}

async function answerFreeText(text: string) {
  if (choosing.value) return;
  choosing.value = true;
  try {
    const pc = pendingChoice.value;
    if (!pc || pc.kind !== "codex") return;
    const requestSid = sid.value;
    const response = await sessionsApi.answerChoice(requestSid, pc.toolId, choiceStep.value, text, false);
    chat.serverChoice[requestSid] = response.pending_choice ?? null;
  } catch {
    showToast({ message: "Send failed", type: "fail" });
  } finally {
    choosing.value = false;
  }
}

// Multi-select: taps only toggle local UI state; the keystrokes are batched
// here — tick every chosen row, drop to "Next", Enter to advance.
function toggleMulti(idx: number) {
  haptic(8);
  const cur = multiSel.value;
  multiSel.value = cur.includes(idx)
    ? cur.filter((i) => i !== idx)
    : [...cur, idx];
}
async function confirmMulti() {
  const step = currentStep.value;
  if (!step || choosing.value) return;
  choosing.value = true;
  haptic();
  try {
    await sessionsApi.sendKeys(
      sid.value,
      multiSelectKeys(multiSel.value, step.options.length)
    );
    advanceStep();
  } catch {
    showToast({ message: "Send failed", type: "fail" });
  } finally {
    choosing.value = false;
  }
}

// The final Enter on the "✔ Submit → Submit answers" screen. Without it a
// multi-question prompt stalls forever on the review screen.
async function submitAnswers() {
  if (choosing.value) return;
  choosing.value = true;
  haptic();
  try {
    await sessionsApi.sendKeys(sid.value, submitAnswersKeys);
    submitted.value = true;
  } catch {
    showToast({ message: "Send failed", type: "fail" });
  } finally {
    choosing.value = false;
  }
}

function sendKey(keys: string) {
  haptic(8);
  sessionsApi.sendKeys(sid.value, keys).catch(() => {
    showToast({ message: "Key send failed", type: "fail" });
  });
}

// ---- meta / actions ----
const actionsOpen = ref(false);
const renameOpen = ref(false);
const renameText = ref("");
const resuming = ref(false);
const archiving = ref(false);
const isArchived = computed(() => !!session.value?.archived_at);
const canResume = computed(() => {
  const s = session.value;
  if (!s) return false;
  if (!["ended", "exited", "crashed"].includes(s.status)) return false;
  // boot() already redirects off a superseded row, but don't offer Resume on
  // one if we somehow land here — the live head is the resumable row.
  if (s.superseded_by) return false;
  if (s.runtime?.control === "acp") {
    return !!s.external_session_id && s.runtime.features.includes("resume");
  }
  // Resumability is per-adapter, and `jsonl_present` answers it for claude
  // ONLY — the backend hardcodes it to false for every other agent because it
  // literally means "the claude JSONL is still on disk". Testing it
  // unconditionally hid Resume on every codex session, even though the resume
  // endpoint supports them (it locates the rollout via rollout_path with a
  // scan fallback). Mirrors the desktop check in views/Sessions.vue.
  const agent = s.agent ?? s.backend ?? "claude";
  if (agent === "claude") {
    return !!s.external_session_id && s.jsonl_present !== false;
  }
  if (agent === "codex") {
    return !!(s.external_session_id || s.rollout_path);
  }
  return false;
});

const actionSheet = computed(() => {
  const s = session.value;
  if (!s) return [];
  const items: { name: string; color?: string; disabled?: boolean }[] = [];
  if (canResume.value) items.push({ name: "Resume" });
  items.push({ name: "Changes" });
  items.push({ name: isArchived.value ? "Unarchive" : "Archive" });
  items.push({ name: "Stop", color: "var(--van-warning-color)" });
  items.push({ name: "Kill", color: "var(--van-danger-color)" });
  items.push({ name: "Purge transcript", color: "var(--van-danger-color)" });
  return items;
});

async function onAction(item: { name: string }) {
  actionsOpen.value = false;
  switch (item.name) {
    case "Resume":
      return doResume();
    case "Changes":
      return openChanges();
    case "Archive":
    case "Unarchive":
      return doArchive();
    case "Stop":
      return stopSession();
    case "Kill":
      return killSession();
    case "Purge transcript":
      return doPurge();
  }
}

/** Fetch `target`'s row into the store.
 *
 *  `target` is captured by the caller, not re-read off `sid` — and the result
 *  is stored BY ID, so a response that arrives after the user has switched
 *  away is still applied, just to the row it is actually about. It is never
 *  wrong, only late; keeping it makes switching back instant. Only the
 *  loading FLAG is epoch-guarded, because that one really does describe "the
 *  screen right now". */
async function loadSession(target: string, epoch: number) {
  if (!target) return;
  loadingMeta.value = true;
  try {
    sessionsStore.upsertOne(await sessionsApi.get(target));
  } catch (e) {
    // 404 is the only answer that means the row is really gone. Everything
    // else is the tunnel — and throwing away a session we can already render
    // (seeded from the drawer's list) because one request blipped turns a
    // hiccup into "Session not found" on a session that is perfectly alive.
    if ((e as { response?: { status?: number } })?.response?.status === 404) {
      sessionsStore.removeOne(target);
      // Also drop it as the remembered session. The router guard reopens that
      // one at "/", so leaving a purged sid there makes every cold start land
      // on a dead session and stay there.
      ui.forget();
      if (epoch === bootEpoch) showToast({ message: "Session not found", type: "fail" });
    } else if (!sessionsStore.byId[target]) {
      showToast({ message: "Could not load session", type: "fail" });
    }
  } finally {
    if (epoch === bootEpoch) loadingMeta.value = false;
  }
}

// A resumed session leaves a chain of dead rows that all share one JSONL: they
// still READ live (shared transcript) but WRITE fails ("session not live") on
// every row but the live head. Follow `superseded_by` to that head so a stale
// activeSid / a tapped dead row lands on the one you can actually send to.
async function resolveLiveHead(row: SessionRow | null): Promise<string | null> {
  if (!row) return null;
  let cur = row;
  const seen = new Set<string>();
  while (cur.superseded_by && !seen.has(cur.id)) {
    seen.add(cur.id);
    try {
      cur = await sessionsApi.get(cur.superseded_by);
    } catch {
      break;
    }
  }
  return cur.id;
}

function attachSocket() {
  if (!asChat.value) return;
  // Never leave a previous socket alive — a lingering one keeps its own ws +
  // heartbeat + reconnect and ingests every event a SECOND time (the "N
  // duplicate messages" bug). Force it down before opening a fresh one.
  teardownSocket();
  // Every one of these describes the session we are LEAVING. Carrying them
  // into the new one is how a healthy session opens under "No messages yet —
  // send one to start." or "Reconnecting… (attempt 4)".
  permanentClose.value = false;
  waiting.value = false;
  emptySession.value = false;
  wsConnected.value = false;
  reconnectAttempt.value = 0;
  socket = useSessionMessageSocket(sid.value, {
    onOpen: () => {
      wsConnected.value = true;
      reconnectAttempt.value = 0;
      permanentClose.value = false;
    },
    onClose: (ev) => {
      wsConnected.value = false;
      if (TERMINAL_CODES.has(ev.code)) {
        permanentClose.value = true;
        stopHydrate(); // don't spin under a "Disconnected" banner
      }
    },
    onReconnect: (attempt) => {
      reconnectAttempt.value = attempt;
    },
    onGaveUp: () => {
      wsConnected.value = false;
      permanentClose.value = true;
      stopHydrate();
    },
    onEvent: (ev) => {
      // Anything at all means the socket is live and answering, which is
      // exactly what "still hydrating" was waiting to find out.
      stopHydrate();
      const t = (ev as { type?: string }).type;
      if (t === "session_status") {
        const st = (ev as { status?: string }).status;
        waiting.value = st === "waiting";
        // `empty` = live session that hasn't produced a transcript yet. Codex
        // registers nothing until the first user turn, so this is the normal
        // state of a freshly spawned one — show the composer and say so
        // rather than looking broken.
        emptySession.value = st === "empty";
      } else {
        waiting.value = false;
        emptySession.value = false;
      }
      if (t === "history_page") loadingOlder.value = false;
      chat.ingest(sid.value, ev);
    },
  });
}

function teardownSocket() {
  socket?.close();
  socket = null;
}

function manualReconnect() {
  teardownSocket();
  permanentClose.value = false;
  reconnectAttempt.value = 0;
  waiting.value = false;
  attachSocket();
}

function onSend(text: string, done: (ok: boolean) => void) {
  // Optimistic bubble goes up for EVERY chattable surface — including
  // native-history (opencode) sessions, whose history WS echoes the user
  // message from OpenCode's own store ~1.5s after the PTY submit; the patch
  // branch in chat.ts preserves the bubble until that echo lands.
  // The optimistic bubble goes up instantly, so unlock + clear the composer
  // RIGHT AWAY — do NOT hold the input hostage to the POST round-trip (over a
  // slow tunnel that lock felt like "huge send latency" even though the message
  // was already on screen). The POST is fire-and-forget; on failure we roll the
  // bubble back and restore the draft. NOTE: the backend dedups auto-RETRIES by
  // client_msg_id (client.ts __idempotent), not by text — a MANUAL resend after
  // a restore is a fresh id, so if a "failed" POST had actually reached the PTY
  // it could double-write. Rare (needs a lost response on a live session); the
  // restore keeps the user's text rather than silently dropping it.
  haptic();
  let optimisticId: string | null = null;
  try {
    optimisticId = chat.addOptimisticUser(sid.value, text);
  } catch {
    optimisticId = null;
  }
  done(true);
  sessionsApi.sendMessage(sid.value, text).catch((e: unknown) => {
    if (optimisticId) chat.removeOptimisticUser(sid.value, optimisticId);
    const err = e as {
      response?: { status?: number };
      code?: string;
      message?: string;
    };
    const status = err?.response?.status;
    let detail: string;
    if (status === 409) detail = "session not live";
    // 503 = the PTY took only part of the message, so it never submitted. Say
    // that rather than "HTTP 503": the agent's composer may hold a partial
    // line, which the user needs to know before they resend.
    else if (status === 503) detail = "the agent isn't reading its input; message not submitted";
    else if (status) detail = `HTTP ${status}`;
    else detail = err?.code || err?.message || "network";
    // eslint-disable-next-line no-console
    console.error("[send] failed", e);
    // Only claim "draft kept" if we actually put the text back — if the user
    // has already started a new message, restore() no-ops and we must not lie.
    const kept = composerRef.value?.restore(text) ?? false;
    showToast({
      message: kept
        ? `Send failed (${detail}) — draft kept`
        : `Send failed (${detail})`,
      type: "fail",
    });
  });
}

async function onInterrupt() {
  if (interrupting.value) return;
  interrupting.value = true;
  haptic(20);
  try {
    await sessionsApi.sendMessage(sid.value, "\u0003");
    showToast({ message: "Interrupted", type: "success", duration: 800 });
  } catch {
    showToast({ message: "Interrupt failed", type: "fail" });
  } finally {
    interrupting.value = false;
  }
}

function openRename() {
  renameText.value = session.value?.title || "";
  renameOpen.value = true;
}
async function doRename() {
  const title = renameText.value.trim();
  if (!title) return;
  try {
    // One write: the header reads the store, so upserting IS updating it.
    sessionsStore.upsertOne(await sessionsApi.patch(sid.value, { title }));
    showToast({ message: "Renamed", type: "success", duration: 800 });
  } catch {
    showToast({ message: "Rename failed", type: "fail" });
  }
}

async function doResume() {
  if (resuming.value) return;
  resuming.value = true;
  try {
    const fresh = await sessionsApi.resume(sid.value, isAcp.value);
    sessionsStore.upsertOne(fresh);
    showToast({ message: "Resumed", type: "success" });
    router.push(`/s/${fresh.id}`);
  } catch {
    showToast({ message: "Resume failed", type: "fail" });
  } finally {
    resuming.value = false;
  }
}

async function doArchive() {
  if (archiving.value) return;
  archiving.value = true;
  try {
    sessionsStore.upsertOne(
      await sessionsApi.setArchived(sid.value, !isArchived.value)
    );
    showToast({ message: isArchived.value ? "Archived" : "Unarchived", duration: 800 });
  } catch {
    showToast({ message: "Failed", type: "fail" });
  } finally {
    archiving.value = false;
  }
}

async function doPurge() {
  try {
    await showConfirmDialog({
      title: "Purge transcript?",
      message: "Deletes this session's saved JSONL + output. Irreversible.",
      confirmButtonText: "Purge",
    });
  } catch {
    return;
  }
  try {
    await sessionsApi.purge(sid.value);
    showToast({ message: "Purged", type: "success" });
  } catch {
    showToast({ message: "Purge failed", type: "fail" });
  }
}

async function stopSession() {
  try {
    await showConfirmDialog({
      title: "Stop session?",
      message: "SIGINT → SIGTERM → SIGKILL (up to 15s).",
      confirmButtonText: "Stop",
    });
  } catch {
    return;
  }
  stopping.value = true;
  try {
    await sessionsApi.stop(sid.value);
    sessionsStore.removeOne(sid.value);
    showToast({ message: "Stopped", type: "success" });
    goAfterRemoval();
  } catch {
    showToast({ message: "Stop failed", type: "fail" });
  } finally {
    stopping.value = false;
  }
}

async function killSession() {
  stopping.value = true;
  try {
    await sessionsApi.kill(sid.value);
    sessionsStore.removeOne(sid.value);
    showToast({ message: "Killed", type: "success" });
    goAfterRemoval();
  } catch {
    showToast({ message: "Kill failed", type: "fail" });
  } finally {
    stopping.value = false;
  }
}

/** After stop/kill, leave this (now dead) chat: open the drawer to pick another. */
function goAfterRemoval() {
  // Forget BEFORE navigating: the router guard resolves the remembered session
  // at "/", so a stale memory here would bounce us straight back into the
  // session we just killed.
  ui.forget();
  router.replace("/");
  ui.openDrawer();
}

// ---- linked-file preview / changes / diff ----
// A markdown link in an assistant message opens the existing guarded backend
// preview without navigating away from the chat (and its live socket).
const previewOpen = ref(false);
const previewPath = ref("");
const previewLine = ref<number | null>(null);
function openFilePreview(target: { path: string; line: number | null }) {
  previewPath.value = target.path;
  previewLine.value = target.line;
  previewOpen.value = true;
}

// The changed-files + diff bottom sheets live in <SessionChangesSheet>, which
// owns its own fetch state; here we just toggle it open.
const changesOpen = ref(false);
function openChanges() {
  changesOpen.value = true;
}

// One switch is now one boot — the route is the only thing that says which
// session is open, so nothing can fire this a second time for the same tap
// (it used to fire three times; see stores/ui.ts). The epoch token is still
// load-bearing for a FAST second tap: two switches can overlap across the
// awaits below, and the older run must not attach its socket over the newer's.
let bootEpoch = 0;

// ---- read receipts ----
// The drawer badge is the only place new-message notifications surface now, so
// something has to mark them read or they never clear. That "something" is a
// user gesture — opening a chat, and leaving it — never an incoming message:
// the Android app raises its tray notification from whatever is still unread
// (polling `only_unread=true` every 10s), so clearing on push would race the
// poller and swallow the alert on a backgrounded phone.
let readReceiptFor: string | null = null;

function sendReadReceipt(target: string | null) {
  if (!target) return;
  notifStore.markSessionRead(target).catch(() => {});
  sessionsStore.clearUnread(target);
}

async function boot() {
  const epoch = ++bootEpoch;
  const target = sid.value;
  // Leaving counts too: replies that landed while you sat in the chat have
  // been read, and would otherwise badge the session you just came from.
  if (readReceiptFor && readReceiptFor !== target) {
    sendReadReceipt(readReceiptFor);
    readReceiptFor = null;
  }
  chat.setActive(target || null);
  teardownSocket();
  if (!target) {
    stopHydrate();
    // Nothing to show yet — nudge the drawer open so the user picks a session.
    ui.openDrawer();
    return;
  }
  ui.remember(target);
  // Keep this row through a live-only list refresh: it may be an ended session
  // reached by deep link, which the drawer's query will never return.
  sessionsStore.pin(target);
  // The read receipt goes out on the GESTURE, not after the meta round trip.
  // Its local half — notifications marked read, the row's badge zeroed — is
  // synchronous, so gating it behind `/api/sessions/{sid}` meant a full tunnel
  // round trip of red dot on a chat already open on screen. Safe to send for a
  // sid we haven't verified: mark-session-read 404s harmlessly on a bogus one.
  sendReadReceipt(target);
  readReceiptFor = target;
  // The cached row already says which agent this is and whether it's a dead
  // resumed row, so the transcript socket does not have to wait behind the
  // meta GET. That round trip was pure dead time before the first message.
  const seeded = sessionsStore.byId[target] ?? null;
  const canAttachEarly =
    !!seeded &&
    !seeded.superseded_by &&
    seeded.runtime?.control !== "acp" &&
    supportsStructuredMessages(seeded);
  if (canAttachEarly) {
    beginHydrate();
    attachSocket();
  }
  await loadSession(target, epoch);
  if (epoch !== bootEpoch) return; // a newer boot superseded us — don't attach
  // If this row was resumed into a newer one, redirect to the live head so the
  // user isn't stranded on a read-only dead row (reads work, sends 409).
  const fresh = sessionsStore.byId[target] ?? null;
  if (fresh?.superseded_by) {
    const head = await resolveLiveHead(fresh);
    if (epoch !== bootEpoch) return;
    if (head && head !== target) {
      router.replace(`/s/${head}`); // re-triggers boot() on the live head
      return;
    }
  }
  if (isAcp.value) {
    teardownSocket();
    stopHydrate();
    return;
  }
  // Reconcile the early attach against what the server actually said: open one
  // if the cache couldn't (cold deep link), close one the fresh row disowns
  // (stale cached agent, or the row turned out not to be chattable).
  if (!socket) {
    beginHydrate();
    attachSocket();
  } else if (!asChat.value) {
    teardownSocket();
    stopHydrate();
  }
}

onMounted(boot);
onBeforeUnmount(() => {
  sendReadReceipt(readReceiptFor);
  readReceiptFor = null;
  chat.setActive(null);
  stopHydrate();
  teardownSocket();
});

// One source, one boot. `route.params.sid` is the whole of "which session is
// open" — see the note in stores/ui.ts for what the second source cost.
watch(
  () => route.params.sid,
  (n, o) => {
    if (n === o) return;
    loadingMeta.value = true;
    boot();
  }
);
</script>

<template>
  <div class="chat-view">
    <!-- top bar -->
    <header class="topbar">
      <button class="icon-btn" aria-label="Sessions" @click="ui.openDrawer()">
        <van-icon name="bars" size="22" />
      </button>
      <div class="title-block" @click="session && openRename()">
        <div class="title-line">
          <span class="dot" :class="session.status" v-if="session" />
          <span class="title-text" :title="fullSessionTitle">
            {{ visibleSessionTitle }}
          </span>
        </div>
        <div v-if="currentTool" class="subline mono">{{ currentTool }}</div>
        <div v-if="session" class="subline">{{ statusLabel }}<span v-if="session.cwd" class="mono"> · {{ session.cwd }}</span></div>
        <!-- Cold deep link: no cached row to seed from, so say we're fetching
             it rather than leaving the sid sitting there looking inert. -->
        <div v-else-if="loadingMeta" class="subline">Loading session…</div>
      </div>
      <button
        v-if="session"
        class="icon-btn"
        aria-label="Actions"
        @click="actionsOpen = true"
      >
        <van-icon name="ellipsis" size="22" />
      </button>
    </header>

    <!-- empty state -->
    <div v-if="!sid || (!loadingMeta && !session)" class="empty">
      <van-empty description="Pick a session">
        <van-button round type="primary" size="small" @click="ui.openDrawer()">
          Open sessions
        </van-button>
      </van-empty>
    </div>

    <template v-else-if="session && isAcp">
      <AcpConversationPanel :key="sid" :sid="sid" :status="session.status"
        :features="session.runtime?.features ?? []" />
    </template>

    <!-- agent with no parseable transcript: terminal card instead of chat -->
    <template v-else-if="!loadingMeta && session && !asChat">
      <TuiSessionCard :session-id="sid" :adapter="agent" :cwd="session.cwd" />
    </template>

    <!-- feature-negotiated structured chat -->
    <template v-else-if="asChat">
      <div v-if="permanentClose" class="banner banner-danger">
        Disconnected —
        <span class="banner-action" @click="manualReconnect">reconnect</span>
      </div>
      <div v-else-if="waiting" class="banner banner-info">
        Waiting for the session to start…
      </div>
      <div v-else-if="emptySession" class="banner banner-info">
        No messages yet — send one to start.
      </div>
      <div v-else-if="!wsConnected && reconnectAttempt > 0" class="banner banner-warn">
        Reconnecting… (attempt {{ reconnectAttempt }})
      </div>

      <MessageStream
        :events="transcript"
        :status="session?.status"
        :session-key="sid"
        :loading="loadingMeta || hydrating"
        :can-load-older="canLoadOlder"
        :loading-older="loadingOlder"
        :nodes="railNodes"
        :offset="railOffset"
        :total="railTotal"
        :subagents="subagents"
        class="stream"
        @load-older="onLoadOlder"
        @load-until="onLoadUntil"
        @preview-file="openFilePreview"
        @open-subagent="openSubagent"
      />

      <!-- Long-running subagents, after their card has scrolled away. Sits in
           the same slot as the picker because both are "something above the
           composer wants you"; they never coexist for long, and a picker
           outranks a status line when they do. -->
      <div v-if="!pendingChoice && chipAgents.length" class="agent-chips">
        <button
          v-for="a in chipAgents"
          :key="a.agent_id"
          type="button"
          class="agent-chip"
          @click="openSubagent(a.agent_id)"
        >
          <span class="chip-spin">◐</span>
          <span class="chip-name">{{ a.tool || "思考中" }}</span>
          <span v-if="a.tool_arg" class="chip-arg" dir="rtl">{{ a.tool_arg }}</span>
          <span class="chip-time">{{ chipElapsed(a.started) }}</span>
          <span class="chip-go">›</span>
        </button>
        <div v-if="chipOverflow" class="chip-more">
          还有 {{ chipOverflow }} 个 agent 在跑
        </div>
      </div>

      <!-- interactive choice panel: tappable options for an in-terminal picker -->
      <ChoicePanel
        v-if="pendingChoice && !nativeHistory"
        :step="currentStep"
        :phase="choicePhase"
        :progress="choiceProgress"
        :selected="multiSel"
        :disabled="choosing"
        @pick="pickOption"
        @answer-text="answerFreeText"
        @toggle="toggleMulti"
        @confirm-multi="confirmMulti"
        @submit="submitAnswers"
        @key="sendKey"
      />

      <MessageInput
        v-if="!nativeHistory || isLive"
        ref="composerRef"
        :interrupting="interrupting"
        :last-user-text="lastUserText"
        :live="isLive"
        placeholder="Message… (prefix with ! to run a shell command)"
        @send="onSend"
        @interrupt="onInterrupt"
      />
      <div v-else class="native-history-note">会话已结束 · 只读查看，桌面 Resume 后可继续</div>
    </template>

    <div v-else class="empty"><van-loading /></div>

    <!-- action sheet -->
    <van-action-sheet
      v-model:show="actionsOpen"
      :actions="actionSheet"
      cancel-text="Cancel"
      close-on-click-action
      @select="onAction"
    />

    <!-- rename -->
    <van-dialog
      v-model:show="renameOpen"
      title="Rename session"
      show-cancel-button
      @confirm="doRename"
    >
      <van-field v-model="renameText" placeholder="New title" class="rename-field" />
    </van-dialog>

    <!-- linked file preview + changed files diff -->
    <FilePreviewOverlay
      v-if="sid"
      :sid="sid"
      :path="previewPath"
      :line="previewLine"
      v-model:show="previewOpen"
    />
    <!-- Child route: a subagent's own transcript, full screen. Rendered here
         (rather than as a sibling route) so this view stays mounted and its
         scroll position survives the round trip. -->
    <router-view />

    <SessionChangesSheet v-if="sid" :sid="sid" v-model:show="changesOpen" />
  </div>
</template>

<style scoped>
.native-history-note {
  flex: none;
  padding: 12px 16px calc(12px + env(safe-area-inset-bottom, 0px));
  color: var(--ink-mute);
  font-size: 12px;
  text-align: center;
  border-top: 1px solid var(--outline-soft);
}
.chat-view {
  display: flex;
  flex-direction: column;
  height: 100vh;
  height: 100dvh;
  background: var(--canvas);
}
.topbar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: calc(env(safe-area-inset-top, 0px) + 6px) 6px 6px;
  background: var(--bg);
  border-bottom: 1px solid var(--outline-soft);
}
.icon-btn {
  flex: none;
  width: 40px;
  height: 40px;
  display: grid;
  place-items: center;
  border: none;
  background: transparent;
  color: var(--text);
  border-radius: 10px;
}
.icon-btn:active {
  background: var(--surface-2);
}
.title-block {
  flex: 1;
  min-width: 0;
  text-align: center;
  line-height: 1.2;
}
.title-line {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
}
.title-text {
  font-weight: 600;
  font-size: 15px;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.subline {
  font-size: 11px;
  color: var(--ink-mute);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding: 0 8px;
}
.mono {
  font-family: var(--font-mono);
}
.dot {
  flex: none;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--text-faint);
}
.dot.running, .dot.starting {
  background: var(--success);
  box-shadow: 0 0 0 0 rgba(74, 138, 94, 0.5);
  animation: pulse 1.8s infinite;
}
.dot.idle { background: var(--success, #6a9a4a); }
.dot.waiting_input, .dot.waiting_auth { background: var(--warning, #c99030); }
@keyframes pulse {
  0% {
    box-shadow: 0 0 0 0 rgba(74, 138, 94, 0.45);
  }
  70% {
    box-shadow: 0 0 0 7px rgba(74, 138, 94, 0);
  }
  100% {
    box-shadow: 0 0 0 0 rgba(74, 138, 94, 0);
  }
}
.stream {
  flex: 1;
  min-height: 0;
}
.empty {
  flex: 1;
  display: grid;
  place-items: center;
  padding: 40px;
}
.banner {
  padding: 6px 12px;
  font-size: 12px;
  text-align: center;
  color: #fff;
}
.banner-danger {
  background: var(--van-danger-color);
}
.banner-warn {
  background: var(--van-warning-color);
}
.banner-info {
  background: var(--accent);
}
.banner-action {
  text-decoration: underline;
  font-weight: 600;
}
.rename-field {
  margin: 12px 0;
}
/* ---- running-subagent chips ---- */
.agent-chips {
  border-top: 1px solid var(--outline-soft);
  background: var(--surface-1);
}
.agent-chip {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 8px 14px;
  background: transparent;
  border: none;
  text-align: left;
  font-size: 12.5px;
  color: var(--text-soft);
  cursor: pointer;
  min-width: 0;
}
.agent-chip:active {
  background: var(--surface-2);
}
.chip-spin {
  display: inline-block;
  animation: chipspin 1.6s linear infinite;
  color: var(--text-faint);
  flex-shrink: 0;
}
@keyframes chipspin {
  to {
    transform: rotate(360deg);
  }
}
@media (prefers-reduced-motion: reduce) {
  .chip-spin {
    animation: none;
  }
}
.chip-name {
  font-family: var(--font-mono);
  font-weight: 600;
  flex-shrink: 0;
  color: var(--text);
}
.chip-arg {
  font-family: var(--font-mono);
  flex: 1;
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  text-align: left;
  color: var(--text-faint);
}
.chip-time {
  margin-left: auto;
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
}
.chip-go {
  flex-shrink: 0;
  color: var(--text-faint);
}
.chip-more {
  padding: 0 14px 8px;
  font-size: 11.5px;
  color: var(--text-faint);
}
</style>

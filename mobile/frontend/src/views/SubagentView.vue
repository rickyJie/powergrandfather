<script setup lang="ts">
/**
 * One subagent's own transcript, full screen.
 *
 * Rendered as a CHILD route of the chat so `ChatView` stays mounted behind it.
 * That is not a styling choice: the chat's scroll position lives in the
 * component, so a sibling route would unmount it and drop the user back at the
 * bottom of a session they were reading in the middle of. Staying mounted also
 * makes back instant, with no reconnect and no history replay.
 *
 * It reuses `MessageStream` and the session's own socket (`?subagent=`), so
 * tool cards, the jump rail and older-history paging all work here for free.
 * What it does NOT reuse is `ChatView` itself — most of that view is session
 * machinery a subagent has none of (meta GET, read receipts, the picker, the
 * composer, the drawer), and gating each piece behind `v-if="!agentId"` would
 * put a permanent conditional in the middle of the busiest screen in the app.
 */
import { ref, computed, onMounted, onBeforeUnmount, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import MessageStream from "@/components/message-stream/MessageStream.vue";
import { useSessionMessageSocket, type ChatWebSocket } from "@/api/ws";
import { useChatStore } from "@/stores/chat";
import { haptic } from "@/stores/ui";

const route = useRoute();
const router = useRouter();
const chat = useChatStore();

const sid = computed(() => (route.params.sid as string | undefined) || "");
const agentId = computed(() => (route.params.agentId as string | undefined) || "");
// The store is keyed by an opaque string, so a subagent needs no schema change
// — and keying by BOTH ids matters: agent ids are unique per session, not
// globally, and a bare agent id would let two sessions share one transcript.
const key = computed(() => `${sid.value}:${agentId.value}`);

const loading = ref(true);
const failed = ref<string | null>(null);
const loadingOlder = ref(false);
let socket: ChatWebSocket | null = null;

const transcript = computed(() => chat.transcripts[key.value] ?? []);
const railNodes = computed(() => chat.railNodes(key.value));
const railTotal = computed(() => chat.railTotal(key.value));
const railOffset = computed(() => chat.historyMeta[key.value]?.offset ?? 0);
const canLoadOlder = computed(() => chat.canLoadOlder(key.value));

// The subagent's own jump rail is usually a single dot — its only role-"user"
// records are the dispatch prompt and tool results, and the latter are
// filtered out server-side. One dot is a rail that cannot be navigated, so
// don't draw the furniture.
const usefulRail = computed(() => (railNodes.value.length > 1 ? railNodes.value : []));

// The dispatch prompt, shown once as the header subline: it is the question
// this whole screen is the answer to.
const dispatchPrompt = computed(() => {
  const first = transcript.value.find((e) => e.type === "user_message");
  return first && "text" in first ? first.text : "";
});

function onLoadOlder() {
  if (loadingOlder.value || !socket) return;
  loadingOlder.value = true;
  socket.send({ type: "load_history", before: railOffset.value });
}
function onLoadUntil(index: number) {
  if (loadingOlder.value || !socket) return;
  if (index >= railOffset.value) return;
  loadingOlder.value = true;
  socket.send({ type: "load_history", before: railOffset.value });
}

// The key this component is currently attached to, held as a plain variable
// rather than re-derived on demand. Two reasons, both load-bearing:
//
//   - `route.params` is already empty by the time `onBeforeUnmount` runs, so a
//     teardown that recomputed the key would clear `":"` and leak the real
//     transcript. That is not hypothetical; it is what the first version did.
//   - the socket's own handler closes over it, so a frame arriving late from a
//     socket we have already replaced writes under the key it was opened for,
//     never under whichever agent is on screen now.
let attachedKey = "";

function attach() {
  detach();
  release();
  const myKey = key.value;
  attachedKey = myKey;
  loading.value = true;
  failed.value = null;
  socket = useSessionMessageSocket(
    sid.value,
    {
      onEvent: (ev) => {
        const t = (ev as { type?: string }).type;
        if (t === "history") loading.value = false;
        if (t === "history_page") loadingOlder.value = false;
        if (t === "error") {
          // 4404 / bad id: a wrong agent id is permanent, so say so instead of
          // leaving a spinner on a screen that will never fill.
          failed.value = (ev as { detail?: string }).detail ?? "打不开这个 agent";
          loading.value = false;
        }
        chat.ingest(myKey, ev);
      },
      onGaveUp: () => {
        loading.value = false;
        failed.value = "连接断开";
      },
    },
    agentId.value,
  );
}

function detach() {
  socket?.close();
  socket = null;
}

/** Drop the transcript rather than letting it ride the store's LRU: that list
 *  is sized for sessions you switch between, and a subagent is a place you
 *  visit once. Leaving it in would evict a real session to hold it. */
function release() {
  if (!attachedKey) return;
  chat.clear(attachedKey);
  attachedKey = "";
}

function back() {
  haptic();
  router.push(`/s/${sid.value}`);
}

onMounted(attach);
// Tapping a second agent from the same chat re-uses this component instance.
watch(key, attach);
onBeforeUnmount(() => {
  detach();
  release();
});
</script>

<template>
  <div class="subagent-view">
    <header class="bar">
      <button class="back" type="button" aria-label="返回会话" @click="back">
        ‹
      </button>
      <div class="titles">
        <div class="title">子 agent</div>
        <div class="subline">{{ dispatchPrompt || agentId }}</div>
      </div>
    </header>

    <div v-if="failed" class="failed">
      {{ failed }}
      <button class="retry" type="button" @click="attach">重试</button>
    </div>

    <MessageStream
      v-else
      :events="transcript"
      :loading="loading"
      :can-load-older="canLoadOlder"
      :loading-older="loadingOlder"
      :nodes="usefulRail"
      :offset="railOffset"
      :total="railTotal"
      class="stream"
      @load-older="onLoadOlder"
      @load-until="onLoadUntil"
    />

    <!-- Deliberately a line of text and not a disabled composer: a greyed-out
         input box invites tapping, over and over, at something that will never
         respond. -->
    <div class="readonly">这是子 agent 的记录，不能回复</div>
  </div>
</template>

<style scoped>
.subagent-view {
  position: fixed;
  inset: 0;
  z-index: 20;
  display: flex;
  flex-direction: column;
  background: var(--canvas);
}
.bar {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--outline-soft);
  background: var(--surface-1);
  flex-shrink: 0;
}
.back {
  width: 36px;
  height: 36px;
  flex-shrink: 0;
  background: transparent;
  border: none;
  color: var(--text);
  font-size: 26px;
  line-height: 1;
  cursor: pointer;
}
.titles {
  min-width: 0;
  flex: 1;
}
.title {
  font-size: 14px;
  font-weight: 600;
  color: var(--text);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.subline {
  font-size: 11.5px;
  color: var(--text-soft);
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.stream {
  flex: 1;
  min-height: 0;
}
.failed {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  color: var(--text-soft);
  font-size: 13px;
}
.retry {
  padding: 8px 18px;
  border-radius: 8px;
  border: 1px solid var(--outline-soft);
  background: var(--surface-1);
  color: var(--text);
  font-size: 13px;
  cursor: pointer;
}
.readonly {
  flex-shrink: 0;
  padding: 12px 14px;
  border-top: 1px solid var(--outline-soft);
  background: var(--surface-1);
  color: var(--text-faint);
  font-size: 12px;
  text-align: center;
}
</style>

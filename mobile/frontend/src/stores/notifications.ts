import { defineStore } from "pinia";
import { computed, ref } from "vue";
import {
  notificationsApi,
  normalizeNotification,
  type NotificationItem,
  type RawNotification,
  useNotificationsSocket,
} from "@/api/notifications";

// Realtime WS is the primary path. This bounds visible-state drift if a proxy,
// old backend, or mobile-network flap prevents the socket from delivering.
export const NOTIFICATION_POLL_INTERVAL_MS = 15_000;

export const useNotificationsStore = defineStore("notifications", () => {
  const items = ref<NotificationItem[]>([]);
  const loading = ref(false);
  let ws: ReturnType<typeof useNotificationsSocket> | null = null;
  let pollTimer: number | null = null;
  let refreshPromise: Promise<void> | null = null;
  let syncPromise: Promise<void> | null = null;
  let lifecycleListening = false;
  let pushSequence = 0;
  const pushedAt = new Map<string, number>();

  const unread = computed(() => items.value.filter((n) => !n.read && !n.dismissed));
  const readOnly = computed(() => items.value.filter((n) => n.read && !n.dismissed));
  // Derive the badge from loaded items so it self-converges across clients:
  // any local mark-read / dismiss / incoming WS push recomputes it.
  const unreadCount = computed(() => unread.value.length);

  // Per-session unread new_message count — the phone's ONLY cross-session
  // "something happened over there" signal now that the bell is gone, so the
  // drawer renders it on the row it belongs to. Derived from `items` for the
  // same reason `unreadCount` is: every push / mark-read / dismiss recomputes
  // it and it can't drift from the list it is summarising.
  //
  // Counts ROWS, not messages, which is exactly what the server's own
  // `unread-summary.by_session` counts: the bus merges a burst of replies from
  // one session into a single row retitled "N new messages".
  const unreadBySession = computed<Record<string, number>>(() => {
    const out: Record<string, number> = {};
    for (const n of items.value) {
      if (n.read || n.dismissed) continue;
      if (n.type !== "new_message" || !n.session_id) continue;
      if (locallyRead.value[n.session_id]?.has(n.id)) continue;
      out[n.session_id] = (out[n.session_id] ?? 0) + 1;
    }
    return out;
  });

  /**
   * Sessions this client has marked read but whose POST we haven't seen land,
   * mapped to the notification ids that were unread at that moment.
   *
   * Without this the badge came BACK: `markSessionRead` swallowed every error
   * and never retried, while `refresh()` replaces `items` wholesale from a
   * server that still thinks they're unread — so one dropped request on the
   * tunnel and the dot reappeared on a chat you were reading. That is the
   * "点了红点还在" half of the bug, distinct from the "slow" half (which was
   * the receipt being sent after a round trip instead of on the tap).
   *
   * Recording IDS rather than a per-session flag is what lets a message that
   * arrives AFTER the receipt still badge normally: it has an id we never saw.
   * Clock-free on purpose — a timestamp watermark would be at the mercy of
   * phone/server skew.
   */
  const locallyRead = ref<Record<string, Set<string>>>({});

  /** True while a session's receipt is still unconfirmed. The drawer uses it
   *  to hold the SERVER-side `unread_count` at zero, which nothing else can
   *  suppress — it's an integer with no ids to match on. */
  function isPendingRead(sessionId: string): boolean {
    return sessionId in locallyRead.value;
  }

  function refresh(): Promise<void> {
    if (refreshPromise) return refreshPromise;
    const sequenceAtStart = pushSequence;
    loading.value = true;
    const current = (async () => {
      try {
        const list = await notificationsApi.list(100);
        const next = [...list.items];

        // A WS push can land while this GET is in flight. Never let the older
        // HTTP snapshot erase that newer push; fold only notifications that
        // arrived after this refresh began back into the response.
        for (const pushed of items.value) {
          if ((pushedAt.get(pushed.id) ?? 0) <= sequenceAtStart) continue;
          const idx = next.findIndex((item) => item.id === pushed.id);
          if (idx >= 0) next[idx] = pushed;
          else next.unshift(pushed);
        }
        items.value = next;

        for (const [id, sequence] of pushedAt) {
          if (sequence <= sequenceAtStart && next.some((item) => item.id === id)) {
            pushedAt.delete(id);
          }
        }

        // A receipt whose session has nothing unread left on the server has
        // done its job — stop suppressing, stop retrying.
        for (const sid of Object.keys(locallyRead.value)) {
          const stillUnread = items.value.some(
            (n) =>
              n.session_id === sid &&
              n.type === "new_message" &&
              !n.read &&
              !n.dismissed,
          );
          if (!stillUnread) delete locallyRead.value[sid];
        }
      } finally {
        loading.value = false;
        refreshPromise = null;
      }
    })();
    refreshPromise = current;
    return current;
  }

  async function markRead(nid: string) {
    // Optimistic update
    const item = items.value.find((n) => n.id === nid);
    if (!item || item.read) return;
    item.read = true;
    try {
      await notificationsApi.markRead(nid);
    } catch {
      item.read = false; // rollback
    }
  }

  async function dismiss(nid: string) {
    const idx = items.value.findIndex((n) => n.id === nid);
    if (idx === -1) return;
    const [removed] = items.value.splice(idx, 1);
    try {
      await notificationsApi.dismiss(nid);
    } catch {
      items.value.splice(idx, 0, removed); // rollback
    }
  }

  /** Clear a session's new-message notifications, locally then server-side.
   *
   *  Opening a conversation — and leaving it — is the read receipt. That used
   *  to be the bell's job; with the bell gone nothing else on the phone ever
   *  marks these read, so they would pile up here AND in the desktop panel
   *  forever — the exact badge noise this is meant to replace.
   *
   *  Local-first so the badge goes quiet on tap instead of a tunnel round-trip
   *  later, and a failed POST leaves a `locallyRead` tombstone so the next
   *  refresh can't undo that — see the note there. */
  async function markSessionRead(sessionId: string) {
    const marked = new Set(locallyRead.value[sessionId] ?? []);
    for (const n of items.value) {
      if (n.session_id === sessionId && n.type === "new_message" && !n.read) {
        n.read = true;
        marked.add(n.id);
      }
    }
    locallyRead.value = { ...locallyRead.value, [sessionId]: marked };
    await flushReadReceipt(sessionId);
  }

  /** Push one receipt to the server, clearing its tombstone on success. */
  async function flushReadReceipt(sessionId: string) {
    try {
      await notificationsApi.markSessionRead(sessionId);
      delete locallyRead.value[sessionId];
    } catch (e) {
      // 404 = the session row is gone, so there is nothing left to clear and
      // no amount of retrying will change that. Anything else is the tunnel:
      // keep the tombstone and try again on the next poll tick.
      const status = (e as { response?: { status?: number } })?.response?.status;
      if (status === 404) delete locallyRead.value[sessionId];
    }
  }

  /** Retry every unconfirmed receipt. Driven by the poll timer. */
  async function flushReadReceipts() {
    for (const sid of Object.keys(locallyRead.value)) {
      await flushReadReceipt(sid);
    }
  }

  /** Insert-or-replace by id (WS pushes may be new items or state updates). */
  function upsert(n: NotificationItem) {
    const idx = items.value.findIndex((x) => x.id === n.id);
    if (idx >= 0) items.value[idx] = n;
    else items.value.unshift(n);
  }

  /** Apply one in-app-sink push. Split out of `ws.onmessage` so the badge
   *  behaviour is reachable without standing up a WebSocket.
   *
   *  Deliberately does NOT auto-clear the chat that happens to be on screen.
   *  The Android app polls `/api/notifications?only_unread=true` every 10s and
   *  raises the tray notification from whatever is still unread — so anything
   *  that marks a row read from a PUSH races that poller and can silently eat
   *  the tray alert. Read receipts are therefore only ever sent from a user
   *  gesture (opening / leaving a chat), never from an incoming message.
   *  See ChatView.sendReadReceipt. */
  function ingestPush(raw: RawNotification) {
    if (!raw || !raw.id) return;
    const normalized = normalizeNotification(raw);
    pushedAt.set(normalized.id, ++pushSequence);
    upsert(normalized);
  }

  function connectWs() {
    if (ws) return;
    // Use the same hardened socket as session/chat streams: app-level ping,
    // unanswered-ping watchdog, exponential reconnect, and foreground wakeup.
    // The old one-shot WebSocket never reconnected because a poll timer always
    // existed; once it dropped, notifications silently degraded to 60s polls.
    ws = useNotificationsSocket({
      onNotification: ingestPush,
      // Notification WS has no replay frame. Re-read on every (re)connect so
      // anything created during the gap appears immediately.
      onOpen: () => {
        syncNow().catch(() => {
          /* polling / the next reconnect retries */
        });
      },
    });
  }

  function disconnectWs() {
    ws?.close();
    ws = null;
  }

  function syncNow(): Promise<void> {
    if (syncPromise) return syncPromise;
    // A lost read-receipt POST may consume a full tunnel timeout. It must not
    // hold the incoming-notification GET behind it: the local tombstone already
    // prevents an overlapping snapshot from resurrecting the cleared badge.
    const current = Promise.all([flushReadReceipts(), refresh()])
      .then(() => undefined)
      .finally(() => {
        syncPromise = null;
      });
    syncPromise = current;
    return current;
  }

  function startPolling(intervalMs = NOTIFICATION_POLL_INTERVAL_MS) {
    stopPolling();
    pollTimer = window.setInterval(() => {
      if (document.visibilityState !== "visible") return;
      syncNow().catch(() => {
        /* transport — the next tick tries again */
      });
    }, intervalMs);
  }

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function syncOnForeground() {
    if (document.visibilityState !== "visible") return;
    syncNow().catch(() => {
      /* socket reconnect / poll fallback retries */
    });
  }

  function startRealtime() {
    connectWs();
    startPolling();
    if (!lifecycleListening) {
      document.addEventListener("visibilitychange", syncOnForeground);
      window.addEventListener("online", syncOnForeground);
      lifecycleListening = true;
    }
    syncNow().catch(() => {
      /* initial tunnel blip — realtime/polling will converge */
    });
  }

  function stopRealtime() {
    disconnectWs();
    stopPolling();
    if (lifecycleListening) {
      document.removeEventListener("visibilitychange", syncOnForeground);
      window.removeEventListener("online", syncOnForeground);
      lifecycleListening = false;
    }
  }

  return {
    items,
    loading,
    unreadCount,
    unreadBySession,
    unread,
    readOnly,
    refresh,
    syncNow,
    markRead,
    markSessionRead,
    flushReadReceipts,
    isPendingRead,
    locallyRead,
    dismiss,
    ingestPush,
    connectWs,
    disconnectWs,
    startPolling,
    stopPolling,
    startRealtime,
    stopRealtime,
  };
});

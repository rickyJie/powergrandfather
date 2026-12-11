import { defineStore } from "pinia";
import { computed, ref } from "vue";
import {
  sessionsApi,
  type SessionRow,
  type SessionListResult,
} from "@/api/sessions";

// Sessions list + row cache. Message-stream state (per session) lives in the
// chat store (same shape as agent conversations) so we don't duplicate
// reactive maps.

const PAGE = 100;

// Statuses where the backend still holds a live, writable PTY. Exported so
// the drawer's Active/History split is derived from the SAME list the query
// uses — two hand-maintained copies would drift, and a status missing from
// one of them makes a perfectly live session render as dead history.
export const LIVE_STATUSES = "starting,running,idle,waiting_input,waiting_auth";
export const LIVE = new Set(LIVE_STATUSES.split(","));

// The terminal states — the complement of LIVE over SessionStatus. Derived
// from the same source as above for the same reason: a status in neither set
// would vanish from the drawer entirely.
export const CLOSED_STATUSES = "crashed,exited,orphaned";
/** How many recently-closed sessions the drawer shows without being asked.
 *  Small on purpose: this is "what was I just doing", not a history browser —
 *  the full list is still one tap away and costs 100 rows over the tunnel. */
export const RECENT_CLOSED_LIMIT = 7;

export const useSessionsStore = defineStore("sessions", () => {
  /**
   * The ONE copy of every session row this client knows about, keyed by id.
   *
   * Keyed — not an array you overwrite — and that is the entire point. The
   * chat header used to hold its own `session` ref that every
   * `/api/sessions/{sid}` response assigned to, last-write-wins. A switch
   * fires more than one of those, so a slow GET for the session you had just
   * LEFT would land after the new one and put the old title back; the header
   * then sat on the wrong session until a second round trip corrected it.
   * That is what "the content switched but the title didn't" was.
   *
   * Writing by id makes it impossible rather than merely guarded: a late
   * response for A lands in `byId.A`, which nothing is rendering. No epoch
   * token to remember at each `await`. And because every reader derives from
   * here, one WS push updates the drawer row and the chat header together.
   */
  const byId = ref<Record<string, SessionRow>>({});
  /** List order as the server returned it; `items` is derived from it. */
  const order = ref<string[]>([]);
  /**
   * Ids that survive a list replace even when the new page doesn't carry them.
   * The open session above all: you can deep-link to an ended session that a
   * live-only refresh will never return, and evicting it would blank the
   * header. Without this, `byId` would instead grow forever on a PWA that is
   * never reloaded.
   */
  const pinned = ref<Set<string>>(new Set());

  const loading = ref(false);
  const loadingMore = ref(false);
  const hasMore = ref(false);
  const error = ref(false);
  const filter = ref<{ status?: string; type?: string; agent?: string }>({});
  // History is fetched only once the user expands that section. Opening the
  // drawer used to pull 100 rows of every status — 227KB over the tunnel to
  // render the 3 live sessions actually on screen, since History starts
  // collapsed. Live-only is 9KB and answers in 8ms server-side.
  const historyLoaded = ref(false);
  /** Rows fetched through pagination — the offset `loadMore` asks from. Kept
   *  separate from `order.length`, which pushes also grow. */
  const fetched = ref(0);

  const items = computed<SessionRow[]>(() =>
    order.value.map((id) => byId.value[id]).filter(Boolean),
  );

  function prune() {
    // recentClosed too: those ids are never in `order` (the live refresh does
    // not ask for closed rows), so without this the section's rows are
    // evicted from `byId` on the very next refresh and render as blanks.
    const keep = new Set([
      ...order.value,
      ...pinned.value,
      ...recentClosed.value,
    ]);
    for (const id of Object.keys(byId.value)) {
      if (!keep.has(id)) delete byId.value[id];
    }
  }

  function applyPage(res: SessionListResult, append: boolean) {
    for (const row of res.items) byId.value[row.id] = row;
    const ids = res.items.map((r) => r.id);
    if (append) {
      const seen = new Set(order.value);
      order.value = [...order.value, ...ids.filter((id) => !seen.has(id))];
      fetched.value += res.items.length;
    } else {
      order.value = ids;
      fetched.value = res.items.length;
      prune();
    }
    hasMore.value = res.has_more; // authoritative flag from the backend
  }

  async function refresh() {
    loading.value = true;
    try {
      // An explicit status filter wins; otherwise fetch just the live set
      // unless the user has already expanded History, in which case they
      // opted into the full list and it must stay accurate.
      const wantAll = !!filter.value.status || historyLoaded.value;
      const res = await sessionsApi.list({
        ...filter.value,
        ...(wantAll ? {} : { status: LIVE_STATUSES }),
        limit: PAGE,
        offset: 0,
      });
      applyPage(res, false);
      error.value = false;
    } catch {
      error.value = true;
    } finally {
      loading.value = false;
    }
  }

  /**
   * The last few closed sessions, fetched alongside the live list.
   *
   * Kept as its own id list rather than filtered out of `order`: `order` is
   * whatever the last query returned, and the live refresh deliberately asks
   * only for live rows — a closed session would never appear in it. These
   * rows still land in `byId`, so every reader (titles, unread badges, WS
   * pushes) works on them unchanged.
   *
   * Ordered by the SERVER on `ended_at`. Sorting here would be wrong on the
   * first render and right on the second, and `ended_at` can be null on an
   * orphaned row, which is precisely the row a client-side sort misplaces.
   */
  const recentClosed = ref<string[]>([]);
  const recentClosedItems = computed<SessionRow[]>(() =>
    recentClosed.value.map((id) => byId.value[id]).filter(Boolean),
  );

  async function loadRecentClosed() {
    try {
      const res = await sessionsApi.list({
        ...filter.value,
        status: CLOSED_STATUSES,
        order: "ended_at",
        limit: RECENT_CLOSED_LIMIT,
        offset: 0,
      });
      for (const row of res.items) byId.value[row.id] = row;
      recentClosed.value = res.items.map((r) => r.id);
    } catch {
      // A convenience section. Failing it must not mark the whole drawer
      // broken — the live list above is what the error banner is about.
    }
  }

  /** Pull the rows behind the collapsed "History" section. Idempotent: the
   *  first expand pays for it, later ones are free. */
  async function loadHistory() {
    if (historyLoaded.value || loadingMore.value) return;
    loadingMore.value = true;
    try {
      const res = await sessionsApi.list({ ...filter.value, limit: PAGE, offset: 0 });
      applyPage(res, false);
      historyLoaded.value = true;
      error.value = false;
    } catch {
      error.value = true;
    } finally {
      loadingMore.value = false;
    }
  }

  async function loadMore() {
    if (loadingMore.value || !hasMore.value) return;
    loadingMore.value = true;
    try {
      const res = await sessionsApi.list({
        ...filter.value,
        limit: PAGE,
        offset: fetched.value,
      });
      applyPage(res, true);
    } finally {
      loadingMore.value = false;
    }
  }

  function setFilter(next: typeof filter.value) {
    filter.value = { ...next };
  }

  /**
   * Insert-or-MERGE one row.
   *
   * Merge, not replace, because `/api/sessions/events` pushes a PARTIAL row —
   * the volatile fields only. It deliberately omits `jsonl_present`, which is
   * `false` for every agent but claude and would otherwise overwrite a correct
   * `true` from the detail GET and hide the Resume button. Merging keeps
   * whatever the detail GET established for fields a push doesn't carry; for a
   * full REST row every key is present, so merge and replace agree.
   */
  function upsertOne(row: Partial<SessionRow> & { id: string }) {
    const known = byId.value[row.id];
    byId.value[row.id] = (known ? { ...known, ...row } : row) as SessionRow;
    if (!order.value.includes(row.id)) order.value = [row.id, ...order.value];
  }

  function upsertMany(rows: (Partial<SessionRow> & { id: string })[]) {
    for (const row of rows) upsertOne(row);
  }

  function removeOne(sid: string) {
    delete byId.value[sid];
    order.value = order.value.filter((id) => id !== sid);
    pinned.value.delete(sid);
  }

  /** Keep `sid`'s row through list replaces — the chat reads it from here. */
  function pin(sid: string) {
    if (!sid) return;
    // One at a time: only ever the open session. A set that accumulated every
    // session ever opened would defeat `prune()`.
    pinned.value = new Set([sid]);
  }

  /** Zero the cached row's unread badge. The server side is cleared by
   *  `notifications.markSessionRead`, but the row in this list was fetched
   *  before that and would keep showing the stale count until something
   *  refreshed it. */
  function clearUnread(sid: string) {
    const row = byId.value[sid];
    if (row && row.unread_count) row.unread_count = 0;
  }

  return {
    byId,
    items,
    order,
    loading,
    loadingMore,
    hasMore,
    error,
    filter,
    historyLoaded,
    recentClosed,
    recentClosedItems,
    loadRecentClosed,
    refresh,
    loadHistory,
    loadMore,
    setFilter,
    upsertOne,
    upsertMany,
    removeOne,
    pin,
    clearUnread,
  };
});

import { beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { sessionsApi } from "@/api/sessions";
import { LIVE_STATUSES, useSessionsStore } from "@/stores/sessions";

/**
 * Opening the drawer used to pull 100 rows of EVERY status — 227KB over the
 * tunnel to render the 3 live sessions actually on screen, because History
 * starts collapsed. Live-only is 9KB and answers in 8ms server-side.
 */
let list: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  setActivePinia(createPinia());
  list = vi.spyOn(sessionsApi, "list").mockResolvedValue({
    count: 3,
    items: [],
    has_more: false,
  } as never);
});

describe("sessions store — what the drawer actually fetches", () => {
  it("asks only for live sessions on open", async () => {
    await useSessionsStore().refresh();

    expect(list).toHaveBeenCalledTimes(1);
    expect(list.mock.calls[0][0]).toMatchObject({ status: LIVE_STATUSES });
  });

  it("does not fetch history until it is expanded", async () => {
    const store = useSessionsStore();
    await store.refresh();
    expect(store.historyLoaded).toBe(false);

    await store.loadHistory();

    // The history call is the unfiltered one.
    expect(list.mock.calls[1][0]?.status).toBeUndefined();
    expect(store.historyLoaded).toBe(true);
  });

  it("expanding history twice costs one request", async () => {
    const store = useSessionsStore();
    await store.loadHistory();
    await store.loadHistory();

    expect(list).toHaveBeenCalledTimes(1);
  });

  it("keeps the full list accurate once history is on screen", async () => {
    // Otherwise a refresh would quietly drop every history row the user is
    // looking at.
    const store = useSessionsStore();
    await store.loadHistory();
    list.mockClear();

    await store.refresh();

    expect(list.mock.calls[0][0]?.status).toBeUndefined();
  });

  it("an explicit status filter is never overridden", async () => {
    const store = useSessionsStore();
    store.setFilter({ status: "exited" });

    await store.refresh();

    expect(list.mock.calls[0][0]).toMatchObject({ status: "exited" });
  });
});

function row(over: Record<string, unknown> = {}) {
  return {
    id: "s1",
    title: "one",
    type: "interactive",
    cwd: "/repo",
    status: "running",
    unread_count: 0,
    jsonl_present: true,
    ...over,
  } as never;
}

/**
 * The store is keyed by id rather than being an array you overwrite, and every
 * reader derives from it. That shape is the fix for the header showing the
 * wrong session: a response can no longer be "late", only "about a different
 * row".
 */
describe("sessions store — one copy of a row, keyed by id", () => {
  it("a write for one session cannot disturb another", async () => {
    const store = useSessionsStore();
    store.upsertOne(row({ id: "a", title: "A" }));
    store.upsertOne(row({ id: "b", title: "B" }));

    // The late response for the session we left.
    store.upsertOne(row({ id: "a", title: "A, fetched slowly" }));

    expect(store.byId["b"].title).toBe("B");
    expect(store.byId["a"].title).toBe("A, fetched slowly");
  });

  it("merges a partial push instead of replacing the row", async () => {
    // `/api/sessions/events` sends only the volatile fields. Replacing would
    // drop `jsonl_present` — hiding Resume on a session that resumes fine.
    const store = useSessionsStore();
    store.upsertOne(row({ id: "a" }));

    store.upsertOne({ id: "a", status: "waiting_auth" } as never);

    expect(store.byId["a"].status).toBe("waiting_auth");
    expect(store.byId["a"].jsonl_present).toBe(true);
    expect(store.byId["a"].cwd).toBe("/repo");
  });

  it("a push for an unknown session joins the list", async () => {
    // Spawned from the desktop while the phone is open.
    const store = useSessionsStore();

    store.upsertOne(row({ id: "fresh" }));

    expect(store.items.map((s) => s.id)).toContain("fresh");
  });

  it("keeps the pinned row through a live-only refresh, and drops the rest", async () => {
    // You can deep-link to an ENDED session, which the drawer's live-only
    // query will never return — evicting it would blank the chat header.
    // Everything else must go, or byId grows forever on a PWA never reloaded.
    const store = useSessionsStore();
    store.upsertOne(row({ id: "ended", status: "exited" }));
    store.upsertOne(row({ id: "stale" }));
    store.pin("ended");
    list.mockResolvedValue({ count: 1, items: [row({ id: "live" })], has_more: false } as never);

    await store.refresh();

    expect(store.byId["ended"]).toBeTruthy();
    expect(store.byId["stale"]).toBeUndefined();
    expect(store.items.map((s) => s.id)).toEqual(["live"]);
  });
});

import { describe, it, expect, beforeEach, vi } from "vitest";
import { mount } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { createRouter, createMemoryHistory } from "vue-router";
import Vant, { PullRefresh } from "vant";

import SessionDrawer from "../../../../frontend/src/components/SessionDrawer.vue";
import { useSessionsStore } from "../../../../frontend/src/stores/sessions";
import { useNotificationsStore } from "../../../../frontend/src/stores/notifications";
import { useChatStore } from "../../../../frontend/src/stores/chat";
import { sessionsApi, type SessionRow } from "../../../../frontend/src/api/sessions";

const router = createRouter({
  history: createMemoryHistory(),
  routes: [{ path: "/:pathMatch(.*)*", component: { template: "<div/>" } }],
});

function row(over: Partial<SessionRow> = {}): SessionRow {
  return {
    id: "s1",
    type: "interactive",
    status: "running",
    cwd: "/repo",
    title: "work",
    agent: "claude",
    unread_count: 0,
    last_activity_ts: "2026-08-26T00:00:00",
    last_assistant_msg: null,
    current_tool: null,
    archived_at: null,
    superseded_by: null,
    ...over,
  } as SessionRow;
}

// The drawer fetches on mount when the store is empty, so rows come from the
// API mock. (It fetches ONCE per app launch — it lives inside a `van-popup`
// that never unmounts. Everything after that arrives on the app-level
// `/api/sessions/events` socket, which App.vue owns.)
async function drawer(rows: SessionRow[] = []) {
  // Honours the `status` filter, because the drawer now makes TWO queries on
  // mount — the live list and a small "recently closed" one. A mock that
  // returns every row to both put the same running session under both
  // headings, which the real server never would.
  vi.spyOn(sessionsApi, "list").mockImplementation(async (params = {}) => {
    const wanted = params.status ? new Set(params.status.split(",")) : null;
    const items = wanted ? rows.filter((r) => wanted.has(r.status)) : rows;
    return { count: items.length, items, has_more: false } as never;
  });
  const w = mount(SessionDrawer, {
    global: { plugins: [Vant, router] },
  });
  await flush();
  return w;
}

const flush = () => new Promise((r) => setTimeout(r, 0));

describe("SessionDrawer", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it("has no bell", async () => {
    const w = await drawer([row()]);

    // A global unread counter says "something, somewhere" and then makes you
    // hunt for it. Removed deliberately — assert it stays removed.
    expect(w.find('[aria-label="Notifications"]').exists()).toBe(false);
    expect(w.html()).not.toContain("van-icon-bell");
  });

  it("truncates automatic titles to eight characters", async () => {
    const w = await drawer([
      row({ title: "这是一个非常长的自动标题", title_manual: false }),
    ]);

    expect(w.find(".row-title").text()).toBe("这是一个非常长的");
    expect(w.find(".row-title").attributes("title")).toBe("这是一个非常长的自动标题");
  });

  it("shows new messages on the session they arrived in", async () => {
    useNotificationsStore().items = [
      {
        id: "n1",
        type: "new_message",
        session_id: "s1",
        title: "1 new message",
        body: "done",
        ts: "2026-08-26T00:00:00",
        read: false,
        dismissed: false,
      },
    ];
    const w = await drawer([row()]);

    expect(w.find(".badge").text()).toBe("1");
  });

  it("does not let an opened-then-left chat mask later messages", async () => {
    // chat.unread[sid] is zeroed on open and never deleted. Under the old
    // `chat.unread[id] ?? row.unread_count` it therefore masked the row
    // forever: every message that arrived after you left that session was
    // invisible. The badge takes the max of its sources for this reason.
    useChatStore().setActive("s1");
    useChatStore().setActive(null);

    const w = await drawer([row({ unread_count: 3 })]);

    expect(w.find(".badge").text()).toBe("3");
  });

  it("a row push moves the status dot with no refetch", async () => {
    // The list used to be fetched exactly once per app launch, so a session
    // going running -> waiting_auth never showed on the phone at all.
    const w = await drawer([row({ status: "running" })]);
    expect(w.find(".dot").classes()).toContain("live");

    useSessionsStore().upsertOne({ id: "s1", status: "waiting_auth" } as never);
    await flush();

    expect(w.find(".dot").classes()).toContain("idle");
  });

  it("refetches the whole list from the header button", async () => {
    // The cold fetch runs at most once per app launch, so when the app-level
    // `/api/sessions/events` socket isn't delivering — tunnel drop, or a
    // backend older than the route — the drawer has no way back to the truth.
    // It sat on the single row ChatView had seeded into the store.
    const w = await drawer([row()]);
    expect(w.findAll(".row")).toHaveLength(1);

    vi.spyOn(useNotificationsStore(), "refresh").mockResolvedValue();
    vi.spyOn(sessionsApi, "list").mockResolvedValue({
      count: 2,
      items: [row(), row({ id: "s2", title: "second" })],
      has_more: false,
    } as never);

    await w.find('[aria-label="Refresh"]').trigger("click");
    await flush();

    expect(w.findAll(".row")).toHaveLength(2);
  });

  it("refetches on the pull gesture as well as the button", async () => {
    const w = await drawer([row()]);
    vi.spyOn(useNotificationsStore(), "refresh").mockResolvedValue();
    const list = vi.spyOn(sessionsApi, "list").mockResolvedValue({
      count: 1,
      items: [row()],
      has_more: false,
    } as never);
    list.mockClear();

    await w.findComponent(PullRefresh).vm.$emit("refresh");
    await flush();

    expect(list).toHaveBeenCalled();
  });

  it("says the fetch failed rather than claiming there are no sessions", async () => {
    // "No sessions" is an answer, and the wrong one on a phone whose link just
    // blipped — it reads as "nothing is running" on a console with six live
    // agents, with no hint that anything went wrong or that retrying helps.
    vi.spyOn(sessionsApi, "list").mockRejectedValue(new Error("tunnel"));

    const w = mount(SessionDrawer, { global: { plugins: [Vant, router] } });
    await flush();

    expect(w.find(".state-msg").exists()).toBe(true);
    // `.text()`, not `.html()`: the dev build keeps template comments in the
    // output, and one of them quotes this very string.
    expect(w.text()).not.toContain("No sessions");
  });

  it("an unconfirmed read receipt holds the server counter at zero", async () => {
    // `unread_count` is a bare integer with no ids to match on, so nothing
    // else can suppress it — and the row push would otherwise reinstate the
    // dot on a chat you have already read.
    const notif = useNotificationsStore();
    vi.spyOn(notif, "isPendingRead").mockReturnValue(true);

    const w = await drawer([row({ unread_count: 3 })]);

    expect(w.find(".badge").exists()).toBe(false);
  });
});

describe("recently closed", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it("shows the last few closed sessions without being asked", async () => {
    // "What was I just doing" is the common reason to reopen an ended
    // session, and it used to cost expanding History — which fetches 100 rows
    // over the tunnel to surface the two you wanted.
    const w = await drawer([
      row({ id: "live", status: "running", title: "current" }),
      row({ id: "dead", status: "exited", title: "finished" }),
    ]);

    expect(w.text()).toContain("Recently closed");
    expect(w.text()).toContain("finished");
  });

  it("asks the server for terminal states in end order", async () => {
    // `ended_at`, not the default start order: a session opened three weeks
    // ago and closed minutes ago must outrank one opened and closed
    // yesterday, and start-order buries it.
    await drawer([row({ id: "dead", status: "exited" })]);

    const calls = vi.mocked(sessionsApi.list).mock.calls.map(([p]) => p ?? {});
    const closed = calls.find((p) => p.status === "crashed,exited,orphaned");
    expect(closed).toBeTruthy();
    expect(closed!.order).toBe("ended_at");
    expect(closed!.limit).toBe(7);
  });

  it("never lists a live session under it", async () => {
    const w = await drawer([row({ id: "live", status: "running", title: "current" })]);

    // The section is absent entirely rather than showing the running session
    // a second time under a heading that would be a lie.
    expect(w.text()).not.toContain("Recently closed");
    expect(w.findAll(".row")).toHaveLength(1);
  });
});

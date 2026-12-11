import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { createRouter, createMemoryHistory } from "vue-router";
import Vant from "vant";

import ChatView from "../../../../frontend/src/views/ChatView.vue";
import { sessionsApi, type SessionRow } from "../../../../frontend/src/api/sessions";
import { useSessionsStore } from "../../../../frontend/src/stores/sessions";
import { useChatStore } from "../../../../frontend/src/stores/chat";
import { notificationsApi } from "../../../../frontend/src/api/notifications";

// Capture the socket's callbacks so a test can deliver (or withhold) the
// transcript the way a real tunnel does — late.
let socketOpts: Record<string, (arg?: unknown) => void> = {};
const socketClose = vi.fn();
const socketConnect = vi.fn();
vi.mock("../../../../frontend/src/api/ws", () => ({
  useSessionMessageSocket: (_sid: string, opts: Record<string, () => void>) => {
    socketConnect();
    socketOpts = opts;
    return { close: socketClose, send: vi.fn() };
  },
}));

// Switching is driven through the ROUTER, because that is now the only thing
// that says which session is open. The view used to accept a second source
// (`ui.activeSid`) and write the route back into it, which is what made one tap
// run boot() three times — so a spec that drove a store field would no longer
// be testing the path a tap actually takes.
const stub = { template: "<div/>" };
const router = createRouter({
  history: createMemoryHistory(),
  routes: [
    { path: "/", name: "home", component: stub },
    { path: "/s/:sid", name: "chat", component: stub },
  ],
});

function row(over: Partial<SessionRow> = {}): SessionRow {
  return {
    id: "s1",
    title: "the one I tapped",
    title_manual: true,
    type: "interactive",
    cwd: "/repo",
    status: "running",
    pid: 1,
    started_at: null,
    ended_at: null,
    exit_code: null,
    external_session_id: null,
    claude_session_id: null,
    last_activity_ts: null,
    unread_count: 0,
    current_tool: null,
    session_project_id: null,
    agent: "claude",
    superseded_by: null,
    ...over,
  } as SessionRow;
}

async function openSession(sid: string) {
  await router.push(`/s/${sid}`);
  await flushPromises();
}

// Mounted views must be torn down between tests. They share the module-level
// router, and ChatView watches `route.params.sid` — so a wrapper left alive
// keeps booting on every later test's navigation, firing its own meta GETs
// against a spy that is counting them. (This is how "one GET per switch"
// first read as four.)
const mounted: { unmount: () => void }[] = [];

async function chatView() {
  const w = mount(ChatView, { global: {
    plugins: [Vant, router],
    stubs: { AcpConversationPanel: { template: '<div class="acp-panel-stub" />' } },
  } });
  mounted.push(w);
  await flushPromises();
  return w;
}

const title = (w: { find: (s: string) => { text: () => string } }) =>
  w.find(".title-text").text();

beforeEach(async () => {
  setActivePinia(createPinia());
  socketOpts = {};
  socketClose.mockClear();
  socketConnect.mockClear();
  await router.push("/");
  await router.isReady();
  // Opening a chat fires a read receipt; let it resolve instead of letting
  // jsdom attempt a real XHR and spray AggregateErrors over the output.
  vi.spyOn(notificationsApi, "markSessionRead").mockResolvedValue(undefined as never);
});

afterEach(() => {
  while (mounted.length) mounted.pop()!.unmount();
  vi.restoreAllMocks();
});

describe("ChatView — switching sessions", () => {
  it("removes a question answered elsewhere even while history still lacks its result", async () => {
    useSessionsStore().upsertOne(row());
    vi.spyOn(sessionsApi, "get").mockResolvedValue(row() as never);
    await openSession("s1");
    const wrapper = await chatView();
    const input = { questions: [{ question: "Initial question?", options: [{ label: "Yes" }] }] };
    const existing = { tool: "AskUserQuestion", tool_id: "q1", input };
    const events = [{ ...existing, type: "tool_use_start", ts: "2026-08-26T00:00:00Z" }];

    socketOpts.onEvent?.({ type: "history", events, pending_choice: existing });
    await flushPromises();
    expect(wrapper.find(".choice-q").text()).toContain("Initial question?");

    socketOpts.onEvent?.({ type: "pending_choice", pending_choice: null, status: "running" });
    await flushPromises();
    expect(wrapper.find(".choice").exists()).toBe(false);

    // Reopening the session can replay the old tool call before its result.
    socketOpts.onEvent?.({ type: "history", events, pending_choice: null });
    await flushPromises();
    expect(wrapper.find(".choice").exists()).toBe(false);

    const nextInput = { questions: [{ question: "New question?", options: [{ label: "No" }] }] };
    socketOpts.onEvent?.({
      type: "pending_choice",
      pending_choice: { tool: "AskUserQuestion", tool_id: "q2", input: nextInput },
    });
    await flushPromises();
    expect(wrapper.find(".choice-q").text()).toContain("New question?");
  });

  it("can infer a picker from history on a server that does not report pending_choice", async () => {
    useSessionsStore().upsertOne(row());
    vi.spyOn(sessionsApi, "get").mockResolvedValue(row() as never);
    await openSession("s1");
    const wrapper = await chatView();

    socketOpts.onEvent?.({
      type: "history",
      events: [{
        type: "tool_use_start", tool: "AskUserQuestion", tool_id: "q1", ts: "2026-08-26T00:00:00Z",
        input: { questions: [{ question: "Legacy question?", options: [{ label: "Yes" }] }] },
      }],
    });
    await flushPromises();
    expect(wrapper.find(".choice-q").text()).toContain("Legacy question?");
  });

  it("opens an ACP panel without attaching the legacy JSONL socket", async () => {
    const acp = row({
      agent: "opencode",
      runtime: {
        binding_id: "binding", conversation_id: "conversation", runtime_epoch: 1,
        profile_id: "acp-v1", profile_schema_version: 1,
        control: "acp", events: "acp", protocol_version: "1",
        features: ["structured_messages", "history", "resume"],
      },
    });
    useSessionsStore().upsertOne(acp);
    vi.spyOn(sessionsApi, "get").mockResolvedValue(acp as never);
    await openSession("s1");
    const wrapper = await chatView();
    expect(wrapper.find(".acp-panel-stub").exists()).toBe(true);
    expect(socketConnect).not.toHaveBeenCalled();
  });

  it("shows only eight characters for an automatically generated title", async () => {
    useSessionsStore().upsertOne(
      row({ title: "这是一个非常长的自动标题", title_manual: false }),
    );
    vi.spyOn(sessionsApi, "get").mockResolvedValue(
      row({ title: "这是一个非常长的自动标题", title_manual: false }) as never,
    );
    await openSession("s1");

    const w = await chatView();

    expect(title(w)).toBe("这是一个非常长的");
    expect(w.find(".title-text").attributes("title")).toBe("这是一个非常长的自动标题");
  });

  it("shows the tapped session's title before the meta GET answers", async () => {
    // The drawer's list already carries title/cwd/agent. Waiting a full
    // /api/sessions/{sid} round trip to use them is what made the header look
    // like it updated slowly — and for that whole round trip it was showing
    // the session the user had just LEFT.
    useSessionsStore().upsertOne(row());
    let resolveGet: (r: SessionRow) => void = () => {};
    vi.spyOn(sessionsApi, "get").mockReturnValue(
      new Promise<SessionRow>((res) => { resolveGet = res; }) as never,
    );
    await openSession("s1");

    const w = await chatView();

    expect(title(w)).toBe("the one I tapped");
    expect(sessionsApi.get).toHaveBeenCalled(); // still in flight

    resolveGet(row({ title: "renamed on the server" }));
    await flushPromises();
    expect(title(w)).toBe("renamed on the server");
  });

  it("never leaves the previous session's title up when the new one is uncached", async () => {
    // Cold deep link: nothing to seed from. The sid is a worse title but it is
    // at least about the right session; the old one is just wrong.
    useSessionsStore().upsertOne(row());
    vi.spyOn(sessionsApi, "get").mockResolvedValue(row() as never);
    await openSession("s1");
    const w = await chatView();
    expect(title(w)).toBe("the one I tapped");

    vi.spyOn(sessionsApi, "get").mockReturnValue(new Promise<SessionRow>(() => {}) as never);
    await openSession("s2-uncached");

    expect(title(w)).not.toBe("the one I tapped");
    expect(title(w)).toBe("s2-uncac"); // sid.slice(0, 8)
  });

  it("a slow GET for the session you LEFT cannot take the header back", async () => {
    // The regression this whole refactor exists for. The header used to be a
    // local ref that every meta response assigned to, last-write-wins, so a
    // request issued for s1 that landed after the switch to s2 put s1's title
    // back — "the content switched but the title didn't". The row now lands in
    // the store keyed by ID, where nothing is rendering it.
    const store = useSessionsStore();
    store.upsertOne(row());
    store.upsertOne(row({ id: "s2", title: "second" }));

    let answerS1: (r: SessionRow) => void = () => {};
    vi.spyOn(sessionsApi, "get").mockImplementation(((sid: string) =>
      sid === "s1"
        ? new Promise<SessionRow>((res) => { answerS1 = res; })
        : Promise.resolve(row({ id: sid, title: "second" }))) as never);

    await openSession("s1");
    const w = await chatView();
    await openSession("s2");
    expect(title(w)).toBe("second");

    // s1's response finally arrives, long after we left it.
    answerS1(row({ id: "s1", title: "the one I tapped" }));
    await flushPromises();

    expect(title(w)).toBe("second");
    // ...and it wasn't thrown away either: it is cached for switching back.
    expect(store.byId["s1"].title).toBe("the one I tapped");
  });

  it("costs exactly one meta GET per switch", async () => {
    // It used to cost three. `ui.activeSid` and `route.params.sid` were both
    // inputs to `sid`, and boot() assigned the route's value back into the
    // store, so the two took two extra rounds to agree — each round a GET, a
    // socket teardown and a fresh 400-event history frame over the tunnel.
    const store = useSessionsStore();
    store.upsertOne(row());
    store.upsertOne(row({ id: "s2", title: "second" }));
    const get = vi
      .spyOn(sessionsApi, "get")
      .mockImplementation((async (sid: string) => row({ id: sid })) as never);

    await openSession("s1");
    await chatView();
    expect(get).toHaveBeenCalledTimes(1);

    get.mockClear();
    socketClose.mockClear();
    await openSession("s2");

    expect(get).toHaveBeenCalledTimes(1);
    expect(get).toHaveBeenCalledWith("s2");
    // One teardown for the session being left, not three.
    expect(socketClose).toHaveBeenCalledTimes(1);
  });

  it("sends the read receipt on the tap, not after the meta GET", async () => {
    // The local half of a receipt is synchronous, so gating it behind
    // /api/sessions/{sid} spent a whole tunnel round trip with the red dot
    // still on a chat that was already open on screen.
    useSessionsStore().upsertOne(row({ unread_count: 3 }));
    vi.spyOn(sessionsApi, "get").mockReturnValue(new Promise<SessionRow>(() => {}) as never);
    await openSession("s1");

    await chatView();

    expect(notificationsApi.markSessionRead).toHaveBeenCalledWith("s1");
    expect(useSessionsStore().byId["s1"].unread_count).toBe(0);
  });

  it("opens the transcript socket off the cached row, not after the GET", async () => {
    useSessionsStore().upsertOne(row());
    vi.spyOn(sessionsApi, "get").mockReturnValue(new Promise<SessionRow>(() => {}) as never);
    await openSession("s1");

    await chatView();

    // The GET is still pending; the socket must already be up, because that
    // round trip was pure dead time before the first message could arrive.
    expect(socketOpts.onEvent).toBeTypeOf("function");
  });

  it('does not claim "No messages yet" while the transcript is still coming', async () => {
    useSessionsStore().upsertOne(row());
    vi.spyOn(sessionsApi, "get").mockResolvedValue(row() as never);
    await openSession("s1");

    const w = await chatView();

    // Meta resolved, socket open, history not delivered yet.
    expect(w.find(".empty-hint").exists()).toBe(false);
    expect(w.find(".loading-hint").exists()).toBe(true);

    socketOpts.onEvent?.({ type: "history", events: [] } as never);
    await flushPromises();

    expect(w.find(".loading-hint").exists()).toBe(false);
  });

  it("shows a cached transcript immediately, with no spinner over it", async () => {
    // Switching back and forth is most of what switching feels like.
    const chat = useChatStore();
    chat.ingest("s1", {
      type: "history",
      events: [{ type: "user_message", ts: "2026-08-26T00:00:00", text: "hi" }],
    } as never);
    useSessionsStore().upsertOne(row());
    vi.spyOn(sessionsApi, "get").mockResolvedValue(row() as never);
    await openSession("s1");

    const w = await chatView();

    expect(w.find(".loading-hint").exists()).toBe(false);
    expect(w.text()).toContain("hi");
  });

  it("keeps a session that is only unreachable, and drops one that is really gone", async () => {
    useSessionsStore().upsertOne(row());

    // Transport blip: the row we can already render must survive it.
    vi.spyOn(sessionsApi, "get").mockRejectedValue(
      Object.assign(new Error("timeout"), { code: "ECONNABORTED" }),
    );
    await openSession("s1");
    const w = await chatView();
    expect(title(w)).toBe("the one I tapped");

    // 404 is the one answer that means gone.
    vi.spyOn(sessionsApi, "get").mockRejectedValue(
      Object.assign(new Error("not found"), { response: { status: 404 } }),
    );
    await openSession("s1-gone");
    expect(title(w)).not.toBe("the one I tapped");
  });

  it("does not carry the previous session's banners into the new one", async () => {
    const store = useSessionsStore();
    store.upsertOne(row());
    store.upsertOne(row({ id: "s2", title: "second" }));
    vi.spyOn(sessionsApi, "get").mockImplementation(
      (async (sid: string) => row({ id: sid })) as never,
    );
    await openSession("s1");
    const w = await chatView();

    socketOpts.onEvent?.({ type: "session_status", status: "empty" } as never);
    await flushPromises();
    expect(w.text()).toContain("No messages yet — send one to start.");

    await openSession("s2");

    // s2 is a different session; nothing has said it is empty.
    expect(w.text()).not.toContain("No messages yet — send one to start.");
  });

  it("a status push moves the header without a refetch", async () => {
    // The header's live dot and status line used to come only from the boot
    // GET, and the session WS sends `session_status` exactly once, at connect
    // — so "running" was frozen for as long as you stayed in the chat.
    const store = useSessionsStore();
    store.upsertOne(row({ status: "running" }));
    vi.spyOn(sessionsApi, "get").mockResolvedValue(row({ status: "running" }) as never);
    await openSession("s1");
    const w = await chatView();
    expect(w.find(".dot").classes()).toContain("running");
    expect(w.text()).toContain("Running");

    store.upsertOne({ id: "s1", status: "waiting_input" });
    await flushPromises();
    expect(w.find(".dot").classes()).toContain("waiting_input");
    expect(w.text()).toContain("Waiting for answer");

    store.upsertOne({ id: "s1", status: "exited" });
    await flushPromises();

    expect(w.find(".dot").classes()).toContain("exited");
    expect(w.find(".dot").classes()).not.toContain("running");
  });
});

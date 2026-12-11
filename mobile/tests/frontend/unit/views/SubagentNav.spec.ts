import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { setActivePinia, createPinia } from "pinia";
import { createRouter, createMemoryHistory } from "vue-router";
import Vant from "vant";

import ChatView from "../../../../frontend/src/views/ChatView.vue";
import SubagentView from "../../../../frontend/src/views/SubagentView.vue";
import { sessionsApi, type SessionRow } from "../../../../frontend/src/api/sessions";
import { useSessionsStore } from "../../../../frontend/src/stores/sessions";
import { useChatStore } from "../../../../frontend/src/stores/chat";
import { notificationsApi } from "../../../../frontend/src/api/notifications";
import type { SubagentState } from "../../../../frontend/src/api/ws-events";

// Capture what the socket factory was asked for. The third argument is the
// whole inbound half of this feature — without it the subagent screen silently
// streams the PARENT transcript, which looks plausible and is wrong.
let lastSocket: { sid: string; subagentId?: string } = { sid: "" };
let lastOpts: { onEvent?: (ev: unknown) => void } = {};
const socketClose = vi.fn();
vi.mock("../../../../frontend/src/api/ws", () => ({
  useSessionMessageSocket: (
    sid: string,
    opts: { onEvent?: (ev: unknown) => void },
    subagentId?: string,
  ) => {
    lastSocket = { sid, subagentId };
    lastOpts = opts;
    return { close: socketClose, send: vi.fn() };
  },
}));

const stub = { template: "<div/>" };
const router = createRouter({
  history: createMemoryHistory(),
  routes: [
    { path: "/", name: "home", component: stub },
    {
      path: "/s/:sid",
      name: "chat",
      component: stub,
      children: [{ path: "a/:agentId", name: "subagent", component: stub }],
    },
  ],
});

const AID = "a641ddee16d71a9f0";

function row(over: Partial<SessionRow> = {}): SessionRow {
  return {
    id: "s1",
    title: "session",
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

function agent(over: Partial<SubagentState> = {}): SubagentState {
  return {
    agent_id: AID,
    status: "running",
    records: 40,
    tools: 12,
    started: "2026-09-08T07:39:00Z",
    updated: "2026-09-08T07:42:00Z",
    tool: "Grep",
    tool_arg: "isSidechain",
    ...over,
  };
}

const mounted: { unmount: () => void }[] = [];

async function chatView() {
  const w = mount(ChatView, { global: { plugins: [Vant, router] } });
  mounted.push(w);
  await flushPromises();
  return w;
}

beforeEach(async () => {
  setActivePinia(createPinia());
  socketClose.mockClear();
  lastSocket = { sid: "" };
  lastOpts = {};
  await router.push("/");
  await router.isReady();
  vi.spyOn(notificationsApi, "markSessionRead").mockResolvedValue(undefined as never);
  vi.spyOn(sessionsApi, "get").mockResolvedValue(row() as never);
  useSessionsStore().upsertOne(row());
});

afterEach(() => {
  while (mounted.length) mounted.pop()!.unmount();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("the running-subagent chip", () => {
  it("keeps a long-running agent visible after its card scrolled away", async () => {
    // Agent lifetimes reach p90 78 minutes. By the time you wonder whether it
    // is still going, the card you launched it from is far up the transcript.
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-09-08T07:42:12Z"));
    await router.push("/s/s1");
    const w = await chatView();
    useChatStore().subagents["s1"] = { [AID]: agent() };
    await flushPromises();

    expect(w.find(".agent-chip").exists()).toBe(true);
    expect(w.find(".chip-name").text()).toBe("Grep");
    expect(w.find(".chip-time").text()).toBe("3:12");
  });

  it("disappears the moment nothing is in flight", async () => {
    // A finished agent's own card carries its outcome; a chip that lingered
    // would be a second, staler copy of it.
    await router.push("/s/s1");
    const w = await chatView();
    useChatStore().subagents["s1"] = { [AID]: agent({ status: "ended" }) };
    await flushPromises();

    expect(w.find(".agent-chip").exists()).toBe(false);
  });

  it("yields the slot to a question that needs answering", async () => {
    // Both live above the composer. A picker is something only the user can
    // clear, so it outranks a status line on the rare occasion they collide.
    await router.push("/s/s1");
    const w = await chatView();
    const chat = useChatStore();
    chat.subagents["s1"] = { [AID]: agent() };
    chat.serverChoice["s1"] = {
      tool: "AskUserQuestion",
      input: {
        questions: [{ question: "which?", options: [{ label: "A" }, { label: "B" }] }],
      },
      tool_id: "toolu_q",
    };
    await flushPromises();

    expect(w.find(".agent-chip").exists()).toBe(false);
  });

  it("goes to that agent when tapped", async () => {
    await router.push("/s/s1");
    const w = await chatView();
    useChatStore().subagents["s1"] = { [AID]: agent() };
    await flushPromises();

    await w.find(".agent-chip").trigger("click");
    await flushPromises();

    expect(router.currentRoute.value.path).toBe(`/s/s1/a/${AID}`);
  });
});

describe("SubagentView", () => {
  async function subagentView() {
    await router.push(`/s/s1/a/${AID}`);
    const w = mount(SubagentView, { global: { plugins: [Vant, router] } });
    mounted.push(w);
    await flushPromises();
    return w;
  }

  it("streams the subagent's file, not its parent's", async () => {
    await subagentView();

    expect(lastSocket).toEqual({ sid: "s1", subagentId: AID });
  });

  it("keys its transcript by session AND agent", async () => {
    // Agent ids are unique per session, not globally. Keying on the bare id
    // would let two sessions share one transcript.
    const w = await subagentView();
    const chat = useChatStore();
    chat.transcripts[`s1:${AID}`] = [
      { type: "assistant_text", ts: "2026-09-08T07:40:00Z", text: "查完了" },
    ];
    await flushPromises();

    // Asserted on the rendered bubble rather than its text: MessageBubble
    // resolves markdown asynchronously, so text would be checking the
    // highlighter's timing, not the key.
    expect(w.findAll(".msg-row.is-assistant")).toHaveLength(1);
    // And the parent's own key stays untouched — this view never writes to it.
    expect(chat.transcripts["s1"]).toBeUndefined();
  });

  it("says it is read-only instead of offering a dead composer", async () => {
    // A greyed-out input box invites tapping, repeatedly, at something that
    // will never respond.
    const w = await subagentView();

    expect(w.find(".readonly").exists()).toBe(true);
    expect(w.findComponent({ name: "MessageInput" }).exists()).toBe(false);
  });

  it("reports a bad agent id rather than spinning forever", async () => {
    const w = await subagentView();
    // The frame the backend sends before closing 4404.
    lastOpts.onEvent?.({ type: "error", detail: "subagent transcript not found" });
    await flushPromises();

    expect(w.find(".failed").text()).toContain("subagent transcript not found");
  });

  it("releases its transcript when closed", async () => {
    // The store's residency list is sized for sessions you switch between; a
    // subagent is somewhere you visit once, and leaving it in would evict a
    // real session to hold it.
    const w = await subagentView();
    const chat = useChatStore();
    chat.transcripts[`s1:${AID}`] = [
      { type: "assistant_text", ts: "2026-09-08T07:40:00Z", text: "x" },
    ];

    mounted.splice(mounted.indexOf(w), 1);
    w.unmount();

    expect(chat.transcripts[`s1:${AID}`]).toBeUndefined();
    expect(socketClose).toHaveBeenCalled();
  });
});

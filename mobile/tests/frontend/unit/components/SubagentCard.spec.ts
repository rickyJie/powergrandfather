import { describe, it, expect } from "vitest";
import { mount } from "@vue/test-utils";
import Vant from "vant";

import MessageStream from "../../../../frontend/src/components/message-stream/MessageStream.vue";
import type {
  SubagentState,
  TranscriptEvent,
} from "../../../../frontend/src/api/ws-events";

const AID = "a641ddee16d71a9f0";
const TID = "toolu_01C2eVwtAvsto4MHzdjazhRY";

/** The tool_use half. Named `Agent` today, `Task` in older releases — nothing
 *  in the card reads the name, which is the point of the last assertion. */
function launch(name = "Agent"): TranscriptEvent {
  return {
    type: "tool_use_start",
    ts: "2026-09-08T07:39:30Z",
    tool: name,
    tool_id: TID,
    input: {
      description: "Adversarial review",
      subagent_type: "general-purpose",
      prompt: "对设计稿做对抗性审阅…",
    },
  };
}

/** Async result: filed the instant the agent is LAUNCHED. No stats exist yet,
 *  and its text is launch metadata rather than any outcome. */
function asyncReceipt(): TranscriptEvent {
  return {
    type: "tool_use_result",
    ts: "2026-09-08T07:39:31Z",
    tool_id: TID,
    ok: true,
    preview: "Async agent launched successfully. …agentId: " + AID,
    agent_id: AID,
    agent_async: true,
    agent_launch_status: "async_launched",
    agent_desc: "Adversarial review",
    agent_model: "claude-opus-5[1m]",
  };
}

/** Sync result: filed at COMPLETION, so it carries what the card needs and
 *  needs no progress frame at all. Note `ok` is true even when it failed. */
function syncResult(overrides = {}): TranscriptEvent {
  return {
    type: "tool_use_result",
    ts: "2026-09-08T07:41:31Z",
    tool_id: TID,
    ok: true,
    preview: "找到三处。",
    agent_id: AID,
    agent_async: false,
    agent_launch_status: "completed",
    agent_type: "Explore",
    agent_duration_ms: 120483,
    agent_tool_count: 17,
    ...overrides,
  } as TranscriptEvent;
}

function note(task_status = "completed"): TranscriptEvent {
  return {
    type: "system_note",
    ts: "2026-09-08T08:00:32Z",
    text: 'Agent "Adversarial review" finished',
    tool_id: TID,
    task_status,
    ...(task_status === "completed" ? {} : { level: "warning" as const }),
  };
}

function running(over: Partial<SubagentState> = {}): Record<string, SubagentState> {
  return {
    [AID]: {
      agent_id: AID,
      status: "running",
      records: 40,
      tools: 12,
      started: "2026-09-08T07:39:34Z",
      updated: "2026-09-08T07:42:34Z",
      tool: "Grep",
      tool_arg: "isSidechain",
      ...over,
    },
  };
}

function card(events: TranscriptEvent[], subagents = {}) {
  return mount(MessageStream, {
    props: { events, subagents },
    global: { plugins: [Vant] },
  });
}

describe("subagent card", () => {
  it("does not claim success while the agent is still working", () => {
    // THE bug this feature exists to fix. An async result reaches the
    // transcript when the agent is LAUNCHED and carries no error, so the card
    // showed a green tick for the entire run — 21 minutes of it in the session
    // this was built against.
    const w = card([launch(), asyncReceipt()], running());
    const status = w.find(".t-status");

    expect(status.text()).toBe("◐");
    expect(status.text()).not.toContain("✓");
  });

  it("shows what the agent is doing right now", () => {
    const w = card([launch(), asyncReceipt()], running());

    expect(w.find(".agent-activity").exists()).toBe(true);
    expect(w.find(".a-tool").text()).toBe("Grep");
    expect(w.find(".a-arg").text()).toBe("isSidechain");
  });

  it("says so plainly when it is between tool calls", () => {
    // No unanswered call is a real state, and reads better than leaving the
    // previous tool name up as though it were still in that call.
    const w = card(
      [launch(), asyncReceipt()],
      running({ tool: undefined, tool_arg: undefined }),
    );

    expect(w.find(".a-tool").exists()).toBe(false);
    expect(w.find(".a-idle").exists()).toBe(true);
  });

  it("collapses back to one line once it has finished", () => {
    // The second line only exists while it is earning its place — every other
    // tool card in the stream is a single dense row.
    const w = card([launch(), asyncReceipt(), note()], running());

    expect(w.find(".t-status").text()).toBe("✓");
    expect(w.find(".agent-activity").exists()).toBe(false);
  });

  it("takes the completion note as the finished signal", () => {
    // For 123 of 204 async launches this note is the ONLY record in the parent
    // transcript that says the agent stopped.
    const before = card([launch(), asyncReceipt()], running());
    const after = card([launch(), asyncReceipt(), note()], running());

    expect(before.find(".t-status").text()).toBe("◐");
    expect(after.find(".t-status").text()).toBe("✓");
  });

  it("distinguishes a killed agent from a finished one", () => {
    // 7 of 355 local notifications are not `completed`. The summary text reads
    // like success regardless, so the glyph has to come from the status field.
    const w = card([launch(), asyncReceipt(), note("killed")], running());

    expect(w.find(".t-status").text()).toBe("✕");
    expect(w.find(".t-status").classes()).toContain("err");
  });

  it("never reads success off the result's ok flag", () => {
    // All 124 sync agent results carry is_error=false — including one whose
    // whole content is "There's an issue with the selected model … you may not
    // have access to it". `ok` cannot mean success here.
    const w = card([launch(), syncResult(), note("failed")]);

    expect(w.find(".t-status").text()).toBe("✕");
  });

  it("renders a finished sync agent with no progress frame at all", () => {
    // Its result is filed at completion, so duration and step count are
    // already in hand — nothing to poll.
    const w = card([launch(), syncResult()], {});

    expect(w.find(".t-status").text()).toBe("✓");
    expect(w.find(".t-time").text()).toBe("2:00");
    expect(w.find(".agent-activity").exists()).toBe(false);
  });

  it("hides the launch receipt instead of showing it as the outcome", async () => {
    // "Async agent launched successfully…" is internal metadata that opens by
    // telling you not to quote it. Showing it under RESULT is worse than
    // showing nothing, because it reads like one.
    const w = card([launch(), asyncReceipt()], running());
    await w.find(".tool-row").trigger("click");

    expect(w.text()).not.toContain("Async agent launched successfully");
    expect(w.text()).toContain("对设计稿做对抗性审阅");
  });

  it("offers a way in, and reports which agent", async () => {
    const w = card([launch(), asyncReceipt()], running());
    await w.find(".tool-row").trigger("click");
    await w.find(".open-agent").trigger("click");

    expect(w.emitted("openSubagent")).toEqual([[AID]]);
  });

  it("names the agent from whichever half of the pair carries it", () => {
    // A sync result has `agentType`; an async one does not, and the type is on
    // the tool_use side as `subagent_type`. Neither shape has both.
    const asyncCard = card([launch(), asyncReceipt()], running());
    const syncCard = card([launch(), syncResult()]);

    expect(asyncCard.find(".t-arg").text()).toContain("general-purpose");
    expect(syncCard.find(".t-arg").text()).toContain("Explore");
  });

  it("survives the tool being renamed again", () => {
    // `Task` -> `Agent` already happened once. Presence of agent_id is the
    // test, never the name.
    const w = card([launch("Task"), asyncReceipt()], running());

    expect(w.find(".t-status").text()).toBe("◐");
    expect(w.find(".agent-activity").exists()).toBe(true);
  });

  it("leaves an ordinary tool card exactly as it was", () => {
    const w = card([
      {
        type: "tool_use_start",
        ts: "2026-09-08T07:39:30Z",
        tool: "Read",
        tool_id: "toolu_plain",
        input: { file_path: "/data/x.py" },
      },
      {
        type: "tool_use_result",
        ts: "2026-09-08T07:39:31Z",
        tool_id: "toolu_plain",
        ok: true,
        preview: "ok",
      },
    ]);

    expect(w.find(".t-status").text()).toBe("✓");
    expect(w.find(".agent-activity").exists()).toBe(false);
    expect(w.find(".t-time").exists()).toBe(false);
  });
});

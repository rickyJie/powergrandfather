import { describe, it, expect, beforeEach } from "vitest";
import { mount } from "@vue/test-utils";
import Vant from "vant";

import MessageStream from "../../../../frontend/src/components/message-stream/MessageStream.vue";
import type { TranscriptEvent } from "../../../../frontend/src/api/ws-events";
import { RAIL_PAGE, RAIL_WINDOW } from "../../../../frontend/src/lib/rail";
import { forgetAllScroll } from "../../../../frontend/src/lib/scrollMemory";

describe("MessageStream", () => {
  it("keeps running after a tool returns and stops only with session state", async () => {
    const events: TranscriptEvent[] = [
      { type: "tool_use_start", ts: "t1", tool: "Bash", tool_id: "t", input: {} },
      { type: "tool_use_result", ts: "t2", tool_id: "t", ok: null, preview: "returned" },
    ];
    const wrapper = mount(MessageStream, { props: { events, status: "running" }, global: { plugins: [Vant] } });
    expect(wrapper.text()).toContain("Thinking");
    expect(wrapper.find(".t-status").text()).toBe("—");
    await wrapper.setProps({ status: "waiting_input" });
    expect(wrapper.text()).not.toContain("Thinking");
    await wrapper.setProps({ status: "idle" });
    expect(wrapper.text()).not.toContain("Thinking");
    wrapper.unmount();
  });
  it("renders user and assistant bubbles", () => {
    const events: TranscriptEvent[] = [
      { type: "user_message", ts: "2026-08-14T00:00:00Z", text: "hi" },
      { type: "assistant_text", ts: "2026-08-14T00:00:01Z", text: "hello" },
    ];
    const wrapper = mount(MessageStream, {
      props: { events },
      global: { plugins: [Vant] },
    });
    const rows = wrapper.findAll(".msg-row");
    expect(rows).toHaveLength(2);
    // 1st is the user (compact right-aligned card)
    expect(rows[0].classes()).toContain("is-user");
    expect(rows[1].classes()).toContain("is-assistant");
  });

  it("renders a machine-injected role-user record as system, not as mine", () => {
    // A headless `claude -p` prompt (CSM's own token-alert helper, a cron
    // skill) is filed under role "user". Rendered in the sage right-aligned
    // card it read as something the user had just sent — 2026-08-30.
    const events: TranscriptEvent[] = [
      {
        type: "user_message",
        ts: "2026-08-14T00:00:00Z",
        text: "Rule that fired: …",
        injected: true,
      },
      { type: "user_message", ts: "2026-08-14T00:00:01Z", text: "hi" },
    ];
    const wrapper = mount(MessageStream, {
      props: { events },
      global: { plugins: [Vant] },
    });
    const rows = wrapper.findAll(".msg-row");
    expect(rows[0].classes()).toContain("is-system");
    expect(rows[0].classes()).not.toContain("is-user");
    // The message the user actually typed is untouched.
    expect(rows[1].classes()).toContain("is-user");
  });

  it("pairs tool_use_start with its tool_use_result", () => {
    const events: TranscriptEvent[] = [
      {
        type: "tool_use_start",
        ts: "2026-08-14T00:00:00Z",
        tool: "bash",
        tool_id: "t1",
        input: { command: "ls" },
      },
      {
        type: "tool_use_result",
        ts: "2026-08-14T00:00:01Z",
        tool_id: "t1",
        ok: true,
        preview: "file1\nfile2",
      },
    ];
    const wrapper = mount(MessageStream, {
      props: { events },
      global: { plugins: [Vant] },
    });
    // `.tool-card` is ToolUseBubble (mobile). `.tool-block` is the DESKTOP
    // ToolUseBlock — this spec was copied from there and kept the old
    // selector, so it silently asserted nothing for as long as it existed.
    const toolBlocks = wrapper.findAll(".tool-card");
    // Two events collapse into one paired tool block
    expect(toolBlocks).toHaveLength(1);
    // Tool name visible in header
    expect(toolBlocks[0].text()).toContain("bash");
  });

  it("shows empty hint when no events", () => {
    const wrapper = mount(MessageStream, {
      props: { events: [] },
      global: { plugins: [Vant] },
    });
    expect(wrapper.find(".empty-hint").exists()).toBe(true);
  });

  it("hides content and shows loading when loading prop true", () => {
    const wrapper = mount(MessageStream, {
      props: { events: [], loading: true },
      global: { plugins: [Vant] },
    });
    expect(wrapper.find(".loading-hint").exists()).toBe(true);
  });
});

describe("MessageStream jump rail", () => {
  const user = (text: string, injected?: boolean) => ({
    type: "user_message" as const,
    ts: "2026-08-25T00:00:00Z",
    text,
    ...(injected ? { injected: true } : {}),
  });
  const assistant = (text: string) => ({
    type: "assistant_text" as const,
    ts: "2026-08-25T00:00:01Z",
    text,
  });

  /** What the server puts in the history frame's `nodes`: every human-typed
   *  message across the WHOLE transcript, machine-injected ones already
   *  dropped. Mirrors `_user_message_index` in `api/sessions.py`. */
  const serverNodes = (events: any[]) =>
    events
      .map((e, i) => ({ e, i }))
      .filter(({ e }) => e.type === "user_message" && !e.injected)
      .map(({ e, i }) => ({ i, text: e.text, ts: e.ts }));

  const mountRail = (events: unknown[], over: Record<string, unknown> = {}) =>
    mount(MessageStream, {
      props: {
        events: events as never,
        nodes: serverNodes(events as any[]) as never,
        offset: 0,
        total: (events as unknown[]).length,
        ...over,
      },
      global: { plugins: [Vant] },
    });

  const railDots = (events: unknown[]) => mountRail(events).findAll(".rail-node");

  it("indexes only what I typed", () => {
    // Rail needs >1 node to render at all.
    const dots = railDots([
      user("first question"),
      assistant("a long reply"),
      user("second question"),
      assistant("another reply"),
    ]);
    expect(dots).toHaveLength(2);
  });

  it("skips machine-injected role-user records", () => {
    // Claude files a skill preamble / compaction recap / auto-continue nudge
    // under role "user"; without the flag the rail points at text the user
    // never wrote.
    const dots = railDots([
      user("real question one"),
      user("Base directory for this skill: /x", true),
      user("This session is being continued…", true),
      user("real question two"),
    ]);
    expect(dots).toHaveLength(2);
  });

  it("skips slash commands", () => {
    const dots = railDots([
      user("real question one"),
      user("/compact"),
      user("real question two"),
    ]);
    expect(dots).toHaveLength(2);
  });

  it("still counts a path that merely starts with a slash", () => {
    const dots = railDots([
      user("/workspace/PowerGrandFather 看一下"),
      user("real question"),
    ]);
    expect(dots).toHaveLength(2);
  });

  it("gives a system note no node at all", () => {
    // A `<task-notification>` (a subagent reporting back) used to arrive as a
    // role-"user" record and put a dot on the rail; the router now collapses it
    // to a system note, so the rail skips it on role alone.
    const dots = railDots([
      user("real question one"),
      { type: "system_note", ts: "2026-08-25T00:00:02Z",
        text: 'Agent "審閱" finished' },
      user("real question two"),
    ]);
    expect(dots).toHaveLength(2);
  });

  // ── the whole session, not the loaded window ────────────────────────────
  it("indexes messages that have not been paged in yet", () => {
    // The regression: history ships only the last 400 events, so on a busy
    // session (~80 events/turn) the rail covered the last handful of turns
    // while its topmost dot still sat at the top as if it were the start.
    const loaded = [user("recent one"), assistant("reply"), user("recent two")];
    const w = mountRail(loaded, {
      // Three older messages the client has never seen.
      nodes: [
        { i: 5, text: "ancient one" },
        { i: 40, text: "ancient two" },
        { i: 90, text: "ancient three" },
        { i: 200, text: "recent one" },
        { i: 202, text: "recent two" },
      ],
      offset: 200,
      total: 203,
    });
    expect(w.findAll(".rail-node")).toHaveLength(5);
  });

  it("asks for older history when an unloaded node is tapped", async () => {
    const w = mountRail([user("recent one"), user("recent two")], {
      nodes: [
        { i: 5, text: "ancient" },
        { i: 200, text: "recent one" },
        { i: 201, text: "recent two" },
      ],
      offset: 200,
      total: 202,
      canLoadOlder: true,
    });
    await w.findAll(".rail-node")[0].trigger("click");

    expect(w.emitted("loadUntil")).toBeTruthy();
    expect(w.emitted("loadUntil")![0]).toEqual([5]);
    // And it says so, rather than looking like a dot that does nothing.
    expect(w.findAll(".rail-node")[0].classes()).toContain("pending");
  });

  it("keeps paging until the target arrives, then stops asking", async () => {
    const w = mountRail([user("recent")], {
      nodes: [{ i: 5, text: "ancient" }, { i: 200, text: "recent" }],
      offset: 200,
      total: 201,
      canLoadOlder: true,
    });
    await w.findAll(".rail-node")[0].trigger("click");
    expect(w.emitted("loadUntil")).toHaveLength(1);

    // A page lands but not far enough back — ask again.
    await w.setProps({ events: [user("older"), user("recent")] as never, offset: 100 });
    expect(w.emitted("loadUntil")).toHaveLength(2);

    // Now the target is in the window: no further requests.
    await w.setProps({
      events: [user("ancient"), user("older"), user("recent")] as never,
      offset: 5,
    });
    expect(w.emitted("loadUntil")).toHaveLength(2);
    expect(w.findAll(".rail-node")[0].classes()).not.toContain("pending");
  });

  it("stops asking when the server says there is nothing older", async () => {
    // Otherwise an unreachable node would loop on every page that arrives.
    const w = mountRail([user("recent")], {
      nodes: [{ i: 5, text: "ancient" }, { i: 200, text: "recent" }],
      offset: 200,
      total: 201,
      canLoadOlder: false,
    });
    await w.findAll(".rail-node")[0].trigger("click");
    await w.setProps({ events: [user("x"), user("recent")] as never, offset: 199 });
    expect(w.emitted("loadUntil")).toHaveLength(1);
  });

  // ── the rail is a window, not the whole list ────────────────────────────
  it("shows at most a windowful of dots however long the session is", () => {
    // Every message getting a dot was correct and unusable: dozens of dots
    // down a phone's right edge is a dotted line, not a control.
    const nodes = Array.from({ length: 40 }, (_, k) => ({ i: k, text: `q${k}` }));
    const w = mountRail([user("only one loaded")], {
      nodes,
      offset: 39,
      total: 40,
    });
    expect(w.findAll(".rail-node")).toHaveLength(RAIL_WINDOW);
  });

  it("opens on the newest messages", () => {
    const nodes = Array.from({ length: 40 }, (_, k) => ({ i: k, text: `q${k}` }));
    const w = mountRail([user("q39")], { nodes, offset: 39, total: 40 });
    const labels = w.findAll(".rail-node").map((d) => d.attributes("aria-label"));
    expect(labels[labels.length - 1]).toContain("message 40 of 40");
  });

  it("spaces the slots evenly, and they do not move", () => {
    // Fixed positions are what make the dots hittable without looking.
    const nodes = Array.from({ length: 40 }, (_, k) => ({ i: k, text: `q${k}` }));
    const w = mountRail([user("q39")], { nodes, offset: 39, total: 40 });
    const tops = w.findAll(".rail-node").map((d) => {
      // `top: calc(24px + (100% - 48px) * <fraction>)` — the chevron zones own
      // the ends of the strip, so the slot track is inset.
      const m = /calc\(24px \+ ([\d.]+) \*/.exec(d.attributes("style") ?? "");
      return parseFloat(m![1]);
    });
    const gaps = tops.slice(1).map((v, k) => v - tops[k]);
    for (const g of gaps) expect(g).toBeCloseTo(gaps[0], 4);
    expect(tops[0]).toBeCloseTo(0, 6);
    expect(tops[tops.length - 1]).toBeCloseTo(1, 6);
  });

  it("does NOT move the window when you tap a dot", async () => {
    // The bug: tapping re-centred the window, so pressing the top dot slid it
    // to the middle and three older dots appeared above — the thing under the
    // finger walked away. A dot moves the transcript; only a chevron moves the
    // rail.
    const nodes = Array.from({ length: 40 }, (_, k) => ({ i: k, text: `q${k}` }));
    const w = mountRail([user("q39")], {
      nodes,
      offset: 39,
      total: 40,
      canLoadOlder: true,
    });
    const labels = () => w.findAll(".rail-node").map((d) => d.attributes("aria-label"));
    const before = labels();
    expect(before[0]).toContain(`message ${40 - RAIL_WINDOW + 1} of 40`);

    await w.findAll(".rail-node")[0].trigger("click");
    expect(labels()).toEqual(before);

    // And it stays put once the jump settles — the follow rule must not sneak
    // the window across at the end of the animation either.
    await new Promise((r) => setTimeout(r, 500));
    await w.vm.$nextTick();
    expect(labels()).toEqual(before);
  });

  it("moves the window on a chevron tap, without touching the transcript", async () => {
    const nodes = Array.from({ length: 40 }, (_, k) => ({ i: k, text: `q${k}` }));
    const w = mountRail([user("q39")], { nodes, offset: 39, total: 40 });
    const first = () => w.findAll(".rail-node")[0].attributes("aria-label");
    expect(first()).toContain(`message ${40 - RAIL_WINDOW + 1} of 40`);

    await w.find(".rail-page-up").trigger("click");

    expect(first()).toContain(`message ${40 - RAIL_WINDOW + 1 - RAIL_PAGE} of 40`);
    // A chevron never jumps: no scroll request goes out.
    expect(w.emitted("loadUntil")).toBeFalsy();
  });

  it("disables the chevron at the end of the list", () => {
    const nodes = Array.from({ length: 40 }, (_, k) => ({ i: k, text: `q${k}` }));
    const w = mountRail([user("q39")], { nodes, offset: 39, total: 40 });
    // Opened at the newest end: nothing newer to page toward.
    expect(w.find(".rail-page-down").attributes("disabled")).toBeDefined();
    expect(w.find(".rail-page-up").attributes("disabled")).toBeUndefined();
  });

  it("charts the whole session in the side bar", () => {
    const nodes = Array.from({ length: 40 }, (_, k) => ({ i: k, text: `q${k}` }));
    const w = mountRail([user("q39")], { nodes, offset: 39, total: 40 });
    const thumb = w.find(".rail-bar-thumb");
    expect(thumb.exists()).toBe(true);
    expect(thumb.attributes("style")).toContain(`top: ${((40 - RAIL_WINDOW) / 40) * 100}%`);
  });

  // ── the tapped dot stays lit ────────────────────────────────────────────
  it("keeps the tapped node highlighted after the jump settles", async () => {
    // The dot you pressed went dark the instant the scroll finished, and the
    // PREVIOUS one lit up: the landing centred the message ~45% down the
    // viewport, and "which node am I on" asks whether a message has passed the
    // fold near the top — so the answer became the turn before it. Deterministic,
    // every single tap.
    const w = mountRail([
      user("first"),
      assistant("reply one"),
      user("second"),
      assistant("reply two"),
      user("third"),
    ]);
    // Let mount's deferred scroll-to-bottom land first; on a device it happens
    // long before a tap, and it legitimately cancels a pending jump.
    await new Promise((r) => setTimeout(r, 0));
    const dots = () => w.findAll(".rail-node");
    await dots()[0].trigger("click");
    expect(dots()[0].classes()).toContain("active");

    // Past the settle timer and the correction pass.
    await new Promise((r) => setTimeout(r, 500));
    await w.vm.$nextTick();
    expect(dots()[0].classes()).toContain("active");
    expect(dots()[1].classes()).not.toContain("active");
  });

  it("hands the highlight back once the reader scrolls themselves", async () => {
    // Pinning is "you asked to be here", not a lock — a real gesture returns
    // control to the geometric rule.
    const w = mountRail([user("first"), assistant("r"), user("second")]);
    await new Promise((r) => setTimeout(r, 0));
    await w.findAll(".rail-node")[0].trigger("click");
    expect(w.findAll(".rail-node")[0].classes()).toContain("active");

    await w.find(".stream").trigger("touchmove");
    await new Promise((r) => requestAnimationFrame(r));
    await w.vm.$nextTick();
    // jsdom reports every rect as zero, so the geometric rule sees "at bottom"
    // and answers with the last node — the point is that it answered at all.
    expect(w.findAll(".rail-node")[1].classes()).toContain("active");
  });

  it("shows no window chrome at all when the whole list fits", () => {
    const w = mountRail([user("a"), assistant("r"), user("b")]);
    expect(w.findAll(".rail-node")).toHaveLength(2);
    expect(w.find(".rail-page-up").exists()).toBe(false);
    expect(w.find(".rail-bar").exists()).toBe(false);
  });
});

describe("MessageStream system notes", () => {
  const row = (events: unknown[]) =>
    mount(MessageStream, {
      props: { events: events as never },
      global: { plugins: [Vant] },
    }).find(".msg-row");

  const note = (text: string, level?: "warning") => ({
    type: "system_note" as const,
    ts: "2026-08-25T00:00:00Z",
    text,
    ...(level ? { level } : {}),
  });

  it("renders as system, not as something the user said", () => {
    const r = row([note('Agent "Brain 代码架构设计" finished')]);
    expect(r.classes()).toContain("is-system");
    expect(r.classes()).not.toContain("is-user");
  });

  it("stays quiet when the task completed normally", () => {
    // 96% of these are routine. Amber on all of them is what made the one that
    // failed impossible to spot.
    expect(row([note('Agent "X" finished')]).classes()).not.toContain("is-warning");
  });

  it("flags a task that did not complete", () => {
    // Class only: the body renders markdown asynchronously, so it is empty at
    // mount. That the text itself carries "[failed]" is the router's contract
    // and is pinned in tests/unit/test_message_router.py.
    const r = row([note('Agent "X" finished [failed]', "warning")]);
    expect(r.classes()).toContain("is-warning");
  });
});

describe("MessageStream remembered position", () => {
  beforeEach(() => forgetAllScroll());

  const ROW_H = 100;
  const VIEW_H = 100;

  const msg = (n: number) => ({
    type: "assistant_text" as const,
    ts: `2026-09-15T00:00:0${n}Z`,
    text: `message ${n}`,
  });

  /** jsdom has no layout, so give it one.
   *
   *  Row `i` sits at `i * ROW_H` in content space; its viewport rect follows
   *  the scroller's live `scrollTop`, which is what makes a single alignment
   *  pass land exactly where the component computed it should.
   */
  function fakeLayout(wrapper: ReturnType<typeof mount>) {
    const scroller = wrapper.find(".stream").element as HTMLElement;
    Object.defineProperty(scroller, "clientHeight", {
      value: VIEW_H, configurable: true,
    });
    Object.defineProperty(scroller, "scrollHeight", {
      value: 10_000, configurable: true,
    });
    scroller.getBoundingClientRect = () =>
      ({ top: 0, bottom: VIEW_H, left: 0, right: 0, height: VIEW_H, width: 0 }) as DOMRect;
    const rows = wrapper.findAll("[data-mts]");
    rows.forEach((row, i) => {
      const el = row.element as HTMLElement;
      el.getBoundingClientRect = () => {
        const top = i * ROW_H - scroller.scrollTop;
        return { top, bottom: top + ROW_H, left: 0, right: 0, height: ROW_H, width: 0 } as DOMRect;
      };
    });
    return scroller;
  }

  const mountStream = (sessionKey: string, events: unknown[]) =>
    mount(MessageStream, {
      props: { events: events as never, sessionKey },
      global: { plugins: [Vant] },
    });

  const settle = async (wrapper: ReturnType<typeof mount>) => {
    await wrapper.vm.$nextTick();
    await wrapper.vm.$nextTick();
  };

  it("puts you back where you were reading, not at the newest message", async () => {
    // The complaint: every session switch landed at the bottom, so coming back
    // to a session you were reading halfway up meant finding your place again.
    const a = [msg(1), msg(2), msg(3), msg(4)];
    const wrapper = mountStream("sid-a", a);
    const scroller = fakeLayout(wrapper);

    // Mid-message-2: its top is 90px above the fold, which is the part a
    // whole-message anchor would throw away.
    scroller.scrollTop = 190;

    await wrapper.setProps({ sessionKey: "sid-b", events: [msg(9)] as never });
    await settle(wrapper);
    await wrapper.setProps({ sessionKey: "sid-a", events: a as never });
    fakeLayout(wrapper);
    await settle(wrapper);

    expect(scroller.scrollTop).toBe(190);
  });

  it("stays pinned for a session you left at the bottom", async () => {
    const a = [msg(1), msg(2)];
    const wrapper = mountStream("sid-a", a);
    const scroller = fakeLayout(wrapper);
    scroller.scrollTop = 0; // clientHeight 100 vs scrollHeight 10000 → not bottom

    // nearBottom() is what decides "was at the bottom", so make it true.
    Object.defineProperty(scroller, "scrollHeight", { value: 100, configurable: true });

    await wrapper.setProps({ sessionKey: "sid-b", events: [msg(9)] as never });
    await settle(wrapper);
    await wrapper.setProps({ sessionKey: "sid-a", events: a as never });
    await settle(wrapper);

    // Pinned means following new messages, which is exactly what the jump
    // button's absence asserts.
    expect(wrapper.find(".jump-btn").exists()).toBe(false);
  });

  it("opens a session it has never seen at the newest message", async () => {
    const wrapper = mountStream("sid-a", [msg(1), msg(2)]);
    const scroller = fakeLayout(wrapper);
    scroller.scrollTop = 190;

    await wrapper.setProps({ sessionKey: "sid-new", events: [msg(7), msg(8)] as never });
    fakeLayout(wrapper);
    await settle(wrapper);

    // No anchor → the bottom, via the scrollHeight fallback (jsdom has no
    // scrollTo).
    expect(scroller.scrollTop).toBe(10_000);
  });

  it("survives a replay that hands back equal-but-different events", async () => {
    // A reconnect replaces the transcript wholesale, so anything keyed on
    // object identity is lost exactly when the tunnel blips. Timestamps are
    // not.
    const a = [msg(1), msg(2), msg(3), msg(4)];
    const wrapper = mountStream("sid-a", a);
    const scroller = fakeLayout(wrapper);
    scroller.scrollTop = 190;

    await wrapper.setProps({ sessionKey: "sid-b", events: [msg(9)] as never });
    await settle(wrapper);
    await wrapper.setProps({
      sessionKey: "sid-a",
      events: a.map((e) => ({ ...e })) as never,   // same content, new objects
    });
    fakeLayout(wrapper);
    await settle(wrapper);

    expect(scroller.scrollTop).toBe(190);
  });
});

describe("MessageStream remembered position, as it actually arrives", () => {
  beforeEach(() => forgetAllScroll());

  const ROW_H = 100;
  const VIEW_H = 100;

  const msg = (n: number) => ({
    type: "assistant_text" as const,
    ts: `2026-09-15T00:00:${String(n).padStart(2, "0")}Z`,
    text: `message ${n}`,
  });

  function fakeLayout(wrapper: ReturnType<typeof mount>) {
    const scroller = wrapper.find(".stream").element as HTMLElement;
    Object.defineProperty(scroller, "clientHeight", { value: VIEW_H, configurable: true });
    Object.defineProperty(scroller, "scrollHeight", { value: 10_000, configurable: true });
    scroller.getBoundingClientRect = () =>
      ({ top: 0, bottom: VIEW_H, left: 0, right: 0, height: VIEW_H, width: 0 }) as DOMRect;
    wrapper.findAll("[data-mts]").forEach((row, i) => {
      const el = row.element as HTMLElement;
      el.getBoundingClientRect = () => {
        const top = i * ROW_H - scroller.scrollTop;
        return { top, bottom: top + ROW_H, left: 0, right: 0, height: ROW_H, width: 0 } as DOMRect;
      };
    });
    return scroller;
  }

  const settle = async (wrapper: ReturnType<typeof mount>) => {
    await wrapper.vm.$nextTick();
    await wrapper.vm.$nextTick();
    await wrapper.vm.$nextTick();
  };

  it("restores a session LONGER than the one you left", async () => {
    // The prepend anchor asks "did the first row change while the count grew",
    // which is indistinguishable from opening a longer session — and it
    // returns early, before the restore ran. So this worked only when the
    // session you came back to was the shorter of the two.
    const long = [msg(1), msg(2), msg(3), msg(4), msg(5)];
    const short = [msg(8)];

    const wrapper = mount(MessageStream, {
      props: { events: long as never, sessionKey: "sid-long" },
      global: { plugins: [Vant] },
    });
    const scroller = fakeLayout(wrapper);
    scroller.scrollTop = 190;

    await wrapper.setProps({ sessionKey: "sid-short", events: short as never });
    await settle(wrapper);
    await wrapper.setProps({ sessionKey: "sid-long", events: long as never });
    fakeLayout(wrapper);
    await settle(wrapper);

    expect(scroller.scrollTop).toBe(190);
  });

  it("restores when the transcript arrives after the switch, not with it", async () => {
    // A switch tears the socket down and reconnects; the history frame comes
    // back over the tunnel a beat — sometimes seconds — later. The first
    // version timed the restore window from the switch, so on any session
    // that was not already resident it had expired before there was a single
    // row to anchor to.
    const a = [msg(1), msg(2), msg(3), msg(4)];
    const wrapper = mount(MessageStream, {
      props: { events: a as never, sessionKey: "sid-a" },
      global: { plugins: [Vant] },
    });
    const scroller = fakeLayout(wrapper);
    scroller.scrollTop = 190;

    await wrapper.setProps({ sessionKey: "sid-b", events: [msg(9)] as never });
    await settle(wrapper);

    // Back to A with nothing yet — this is what the screen shows while the
    // socket reconnects.
    await wrapper.setProps({ sessionKey: "sid-a", events: [] as never });
    await settle(wrapper);
    expect(scroller.scrollTop).toBe(10_000); // pinned to the bottom meanwhile

    // …and now the history frame lands, well past any window measured from
    // the switch.
    await new Promise((r) => setTimeout(r, 60));
    await wrapper.setProps({ events: a as never });
    fakeLayout(wrapper);
    await settle(wrapper);

    expect(scroller.scrollTop).toBe(190);
  });

  it("gives up correcting once you have landed and stopped", async () => {
    // The window still exists — it just starts when the anchor is first
    // applied. Without an end, a message arriving ten minutes later would
    // drag the view back to a place the reader had long since left.
    const a = [msg(1), msg(2), msg(3), msg(4)];
    const wrapper = mount(MessageStream, {
      props: { events: a as never, sessionKey: "sid-a" },
      global: { plugins: [Vant] },
    });
    const scroller = fakeLayout(wrapper);
    scroller.scrollTop = 190;

    await wrapper.setProps({ sessionKey: "sid-b", events: [msg(9)] as never });
    await settle(wrapper);
    await wrapper.setProps({ sessionKey: "sid-a", events: a as never });
    fakeLayout(wrapper);
    await settle(wrapper);
    expect(scroller.scrollTop).toBe(190);

    // The reader moves on; a later event must not re-anchor them.
    scroller.scrollTop = 400;
    await wrapper.find(".stream").trigger("touchmove");
    await wrapper.setProps({ events: [...a, msg(5)] as never });
    fakeLayout(wrapper);
    await settle(wrapper);

    expect(scroller.scrollTop).toBe(400);
  });
});

describe("MessageStream restore, when the anchor is older than the tail", () => {
  beforeEach(() => forgetAllScroll());

  const ROW_H = 100;
  const VIEW_H = 100;
  const msg = (n: number) => ({
    type: "assistant_text" as const,
    ts: `2026-09-15T00:00:${String(n).padStart(2, "0")}Z`,
    text: `message ${n}`,
  });

  function fakeLayout(wrapper: ReturnType<typeof mount>) {
    const scroller = wrapper.find(".stream-wrap > .stream").element as HTMLElement;
    Object.defineProperty(scroller, "clientHeight", { value: VIEW_H, configurable: true });
    Object.defineProperty(scroller, "scrollHeight", { value: 10_000, configurable: true });
    scroller.getBoundingClientRect = () =>
      ({ top: 0, bottom: VIEW_H, left: 0, right: 0, height: VIEW_H, width: 0 }) as DOMRect;
    wrapper.findAll("[data-mts]").forEach((row, i) => {
      const el = row.element as HTMLElement;
      el.getBoundingClientRect = () => {
        const top = i * ROW_H - scroller.scrollTop;
        return { top, bottom: top + ROW_H, left: 0, right: 0, height: ROW_H, width: 0 } as DOMRect;
      };
    });
    return scroller;
  }

  const settle = async (wrapper: ReturnType<typeof mount>) => {
    for (let i = 0; i < 3; i++) await wrapper.vm.$nextTick();
  };

  it("asks for the page it needs instead of giving up at the bottom", async () => {
    // The real failure, measured against a live transcript: park at scrollTop
    // 1086 inside a paged-back view, switch away, come back — 316 rows became
    // 210 and the view landed at 9393. The position was remembered perfectly;
    // the message to put it against was no longer in what the reconnect ships.
    const older = [msg(1), msg(2), msg(3)];
    const tail = [msg(4), msg(5), msg(6)];

    const wrapper = mount(MessageStream, {
      props: {
        events: [...older, ...tail] as never,
        sessionKey: "sid-a",
        canLoadOlder: true,
        offset: 3,
      },
      global: { plugins: [Vant] },
    });
    const scroller = fakeLayout(wrapper);
    scroller.scrollTop = 90; // reading msg(1), in the older page

    await wrapper.setProps({ sessionKey: "sid-b", events: [msg(9)] as never });
    await settle(wrapper);

    // Back, with only the tail — what a fresh history frame contains.
    await wrapper.setProps({ sessionKey: "sid-a", events: tail as never });
    fakeLayout(wrapper);
    await settle(wrapper);
    expect(wrapper.emitted("loadOlder")?.length).toBeGreaterThan(0);

    // The page arrives and the reader lands on the message they were on.
    await wrapper.setProps({ events: [...older, ...tail] as never, offset: 0 });
    fakeLayout(wrapper);
    await settle(wrapper);

    expect(scroller.scrollTop).toBe(90);
  });

  it("stops asking once the server says there is nothing older", async () => {
    // An anchor can be gone for good — a compaction, a purge. Walking the
    // whole transcript to look for it is a round trip per page over a tunnel.
    const wrapper = mount(MessageStream, {
      props: {
        events: [msg(4), msg(5)] as never,
        sessionKey: "sid-a",
        canLoadOlder: false,
      },
      global: { plugins: [Vant] },
    });
    const scroller = fakeLayout(wrapper);
    scroller.scrollTop = 90;

    await wrapper.setProps({ sessionKey: "sid-b", events: [msg(9)] as never });
    await settle(wrapper);
    await wrapper.setProps({ sessionKey: "sid-a", events: [msg(7), msg(8)] as never });
    fakeLayout(wrapper);
    await settle(wrapper);

    expect(wrapper.emitted("loadOlder")).toBeUndefined();
    expect(scroller.scrollTop).toBe(10_000);
  });
});

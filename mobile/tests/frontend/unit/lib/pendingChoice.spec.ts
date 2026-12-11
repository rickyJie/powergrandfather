import { describe, it, expect } from "vitest";
import {
  detectPendingChoice,
  pendingChoiceFromServer,
  arrowSelectKeys,
  multiSelectKeys,
  submitAnswersKeys,
} from "../../../../frontend/src/lib/pendingChoice";
import type { TranscriptEvent } from "../../../../frontend/src/api/ws-events";

// Derive the raw key bytes from the exported helper so the tests never hand-type
// the ESC control sequence (which JSON-escaping mangles). arrowSelectKeys(1) is
// "<down><enter>", so its head is one down-arrow and its tail is Enter.
const ENTER = arrowSelectKeys(0); // just "\r"
const DOWN = arrowSelectKeys(1).slice(0, -ENTER.length); // one down-arrow
const SPACE = " ";

const toolStart = (tool: string, tool_id: string, input: unknown): TranscriptEvent =>
  ({ type: "tool_use_start", ts: "t", tool, tool_id, input } as never);
const toolResult = (tool_id: string): TranscriptEvent =>
  ({ type: "tool_use_result", ts: "t", tool_id, ok: true, preview: "" } as never);
const asst = (text: string): TranscriptEvent =>
  ({ type: "assistant_text", ts: "t", text } as never);

describe("detectPendingChoice", () => {
  it("uses Codex digit shortcuts and retains async questions after a receipt", () => {
    const request = toolStart("functions.request_user_input_async", "q", {
      questions: [{ title: "Pick one", options: ["A", "B"] }],
    });
    const receipt: TranscriptEvent = {
      type: "tool_use_result", ts: "t2", tool_id: "q", ok: null,
      preview: '{"accepted":true}', pending_resolved: false,
    };
    const pc = detectPendingChoice([request, receipt, toolStart("Bash", "b", {})]);
    expect(pc?.kind).toBe("codex");
    expect(pc?.steps[0].options.map((o) => o.keys)).toEqual(["1", "2"]);
    expect(detectPendingChoice([request, receipt, toolResult("q")])).toBeNull();
  });

  it("restores Codex question progress and supports freeform-only questions", () => {
    const pc = pendingChoiceFromServer({ tool: "request_user_input", tool_id: "q", step: 1,
      input: { questions: [{ question: "Choose", options: [{ label: "A" }] }, { question: "Details" }] },
    });
    expect(pc?.initialStep).toBe(1);
    expect(pc?.steps[1].freeText).toBe(true);
  });
  it("returns null when there is no interactive tool_use", () => {
    expect(detectPendingChoice([asst("hi")])).toBeNull();
    expect(detectPendingChoice([toolStart("Bash", "b1", {})])).toBeNull();
  });

  it("extracts AskUserQuestion options from the tool input", () => {
    const input = {
      questions: [
        {
          question: "Pick one",
          options: [
            { label: "Alpha", description: "the a" },
            { label: "Beta" },
          ],
        },
      ],
    };
    const pc = detectPendingChoice([toolStart("AskUserQuestion", "q1", input)]);
    expect(pc).not.toBeNull();
    expect(pc!.kind).toBe("ask");
    expect(pc!.steps).toHaveLength(1);
    expect(pc!.steps[0].question).toBe("Pick one");
    expect(pc!.steps[0].multiSelect).toBe(false);
    expect(pc!.steps[0].options.map((o) => o.label)).toEqual(["Alpha", "Beta"]);
    expect(pc!.steps[0].options[0].desc).toBe("the a");
    // option 0 = just Enter; option 1 = one down + Enter
    expect(pc!.steps[0].options[0].keys).toBe(arrowSelectKeys(0));
    expect(pc!.steps[0].options[1].keys).toBe(arrowSelectKeys(1));
  });

  it("keeps EVERY sub-question of a multi-question AskUserQuestion", () => {
    const input = {
      questions: [
        { question: "Q1", options: [{ label: "A" }, { label: "B" }] },
        { question: "Q2", options: [{ label: "C" }] },
        { question: "Q3", options: [{ label: "D" }, { label: "E" }, { label: "F" }] },
      ],
    };
    const pc = detectPendingChoice([toolStart("AskUserQuestion", "q1", input)]);
    expect(pc!.steps).toHaveLength(3);
    expect(pc!.steps.map((s) => s.question)).toEqual(["Q1", "Q2", "Q3"]);
    // Each sub-question is a fresh picker → per-step index navigation resets.
    expect(pc!.steps[2].options[2].keys).toBe(arrowSelectKeys(2));
  });

  it("carries the multiSelect flag per sub-question", () => {
    const input = {
      questions: [
        { question: "Q1", multiSelect: true, options: [{ label: "A" }] },
        { question: "Q2", options: [{ label: "B" }] },
      ],
    };
    const pc = detectPendingChoice([toolStart("AskUserQuestion", "q1", input)]);
    expect(pc!.steps.map((s) => s.multiSelect)).toEqual([true, false]);
  });

  it("drops sub-questions that carry no options", () => {
    const input = {
      questions: [
        { question: "Q1", options: [{ label: "A" }] },
        { question: "Q2 (free text)", options: [] },
      ],
    };
    const pc = detectPendingChoice([toolStart("AskUserQuestion", "q1", input)]);
    expect(pc!.steps).toHaveLength(1);
    expect(pc!.steps[0].question).toBe("Q1");
  });

  it("offers fixed approve/keep choices for ExitPlanMode", () => {
    const pc = detectPendingChoice([toolStart("ExitPlanMode", "p1", { plan: "do x" })]);
    expect(pc!.kind).toBe("plan");
    expect(pc!.steps).toHaveLength(1);
    expect(pc!.steps[0].options).toHaveLength(2);
  });

  it("is cleared once the tool has a result (answered)", () => {
    const events = [
      toolStart("AskUserQuestion", "q1", { questions: [{ options: [{ label: "A" }] }] }),
      toolResult("q1"),
    ];
    expect(detectPendingChoice(events)).toBeNull();
  });

  it("only considers the MOST RECENT tool_use", () => {
    const events = [
      toolStart("AskUserQuestion", "q1", { questions: [{ options: [{ label: "A" }] }] }),
      toolStart("Bash", "b1", {}), // newer, non-interactive → no pending choice
    ];
    expect(detectPendingChoice(events)).toBeNull();
  });
});

describe("arrowSelectKeys", () => {
  it("builds down-arrows + Enter", () => {
    expect(arrowSelectKeys(0)).toBe(ENTER);
    expect(arrowSelectKeys(2)).toBe(DOWN + DOWN + ENTER);
  });
});

describe("multiSelectKeys", () => {
  it("ticks each chosen row top-down then drops to Next + Enter", () => {
    // 4 real options → "Type something" at row 4, "Next" at row 5. Ticking rows
    // 0 and 2: Space at 0, down×2 + Space at 2, down×3 to reach Next, Enter.
    expect(multiSelectKeys([0, 2], 4)).toBe(
      SPACE + DOWN.repeat(2) + SPACE + DOWN.repeat(3) + ENTER
    );
  });
  it("sorts + dedups indices so the cursor only moves downward", () => {
    expect(multiSelectKeys([2, 0, 2], 4)).toBe(multiSelectKeys([0, 2], 4));
  });
  it("with nothing ticked just walks to Next and confirms", () => {
    // 3 real options → Next at row 4; no toggles, just down×4 + Enter.
    expect(multiSelectKeys([], 3)).toBe(DOWN.repeat(4) + ENTER);
  });
});

describe("submitAnswersKeys", () => {
  it("is a bare Enter for the final Submit screen", () => {
    expect(submitAnswersKeys).toBe(ENTER);
  });
});

// ---------------------------------------------------------------------------
// Server-sourced picker (PreToolUse hook)
// ---------------------------------------------------------------------------
//
// The transcript is not a reliable carrier for a question that has not been
// answered yet. Claude normally writes the tool_use immediately, but on
// 2026-08-31 a session held a whole assistant turn back for 40 minutes and it
// only reached disk once the question had been answered from the desktop —
// the chat screen knew the session was blocked and had nothing to render for
// the entire time. The hook fires when the picker appears, so this path does
// not depend on that write landing.

describe("pendingChoiceFromServer", () => {
  const ASK_INPUT = {
    questions: [
      {
        question: "Where do the samples come from?",
        options: [{ label: "A path" }, { label: "Synthetic" }],
      },
    ],
  };

  it("returns null for nothing pending", () => {
    expect(pendingChoiceFromServer(null)).toBeNull();
    expect(pendingChoiceFromServer(undefined)).toBeNull();
  });

  it("builds the same panel the transcript path would", () => {
    const fromHook = pendingChoiceFromServer({
      tool: "AskUserQuestion",
      tool_id: "toolu_1",
      input: ASK_INPUT,
    });
    const fromTranscript = detectPendingChoice([
      toolStart("AskUserQuestion", "toolu_1", ASK_INPUT),
    ]);
    // Identical parsing, only the source differs — the two must never disagree
    // about what a given tool input means.
    expect(fromHook).toEqual(fromTranscript);
  });

  it("synthesises a stable id when the hook omits one", () => {
    // The answer state machine resets whenever toolId changes. An empty id that
    // later flipped to the transcript's real one would rewind a half-answered
    // multi-question picker back to question 1.
    const a = pendingChoiceFromServer({
      tool: "AskUserQuestion",
      input: ASK_INPUT,
      ts: "2026-08-31T13:36:42Z",
    });
    const b = pendingChoiceFromServer({
      tool: "AskUserQuestion",
      input: ASK_INPUT,
      ts: "2026-08-31T13:36:42Z",
    });
    expect(a?.toolId).toBeTruthy();
    expect(a?.toolId).toBe(b?.toolId);
  });

  it("gives different calls different ids", () => {
    const a = pendingChoiceFromServer({
      tool: "AskUserQuestion", input: ASK_INPUT, ts: "2026-08-31T10:00:00Z",
    });
    const b = pendingChoiceFromServer({
      tool: "AskUserQuestion", input: ASK_INPUT, ts: "2026-08-31T11:00:00Z",
    });
    expect(a?.toolId).not.toBe(b?.toolId);
  });

  it("handles ExitPlanMode too", () => {
    const pc = pendingChoiceFromServer({ tool: "ExitPlanMode", input: {} });
    expect(pc?.kind).toBe("plan");
    expect(pc?.steps[0].options).toHaveLength(2);
  });

  it("ignores a tool that is not a picker", () => {
    expect(pendingChoiceFromServer({ tool: "Bash", input: { command: "ls" } })).toBeNull();
  });

  it("returns null when the question carries no options", () => {
    expect(
      pendingChoiceFromServer({
        tool: "AskUserQuestion",
        input: { questions: [{ question: "free text?" }] },
      })
    ).toBeNull();
  });
});

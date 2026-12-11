import type { TranscriptEvent } from "@/api/ws-events";

// Detect when the session is blocked on an in-terminal picker whose options we
// can render as tappable buttons (rather than making the user drive a raw TUI).
//
// Source of options:
//   - AskUserQuestion: options are STRUCTURED in the tool_use input. A single
//     tool_use can bundle 1-4 questions; the CLI renders them as a tab bar and
//     walks through them one screen at a time, then shows a final "✔ Submit"
//     review screen that needs one more Enter to actually submit.
//   - ExitPlanMode: fixed approve/keep-planning choices (the plan text is in
//     the input, but the choice list is the CLI's, not the tool's).
//
// Answering has no dedicated API — we write raw key sequences to the PTY,
// calibrated against the real picker (hint line: "Enter to select · Tab/Arrow
// keys to navigate · Esc to cancel"). The multi-question state machine lives in
// ChatView because the transcript emits NOTHING between sub-questions (a single
// tool_use_result lands only after the final Submit), so progress is tracked
// client-side.

const DOWN = "[B"; // ESC [ B — down arrow
const ENTER = "\r";
const SPACE = " ";

/** Move the cursor from the first option down to `index`, then confirm. Used
 *  for single-select questions and plan approval: Enter picks the highlighted
 *  row and auto-advances to the next question (or the Submit screen). */
export function arrowSelectKeys(index: number): string {
  return DOWN.repeat(Math.max(0, index)) + ENTER;
}

/** Key sequence for ONE multi-select question. The picker starts at row 0 with
 *  Space toggling the highlighted checkbox; after ticking every chosen row we
 *  drop to the "Next" row (which sits just past the real options + the injected
 *  "Type something" row) and press Enter to advance. `indices` are toggled in
 *  ascending order so the cursor only ever moves downward. */
export function multiSelectKeys(indices: number[], optionCount: number): string {
  const sorted = [...new Set(indices)].filter((i) => i >= 0).sort((a, b) => a - b);
  let cursor = 0;
  let out = "";
  for (const target of sorted) {
    out += DOWN.repeat(target - cursor) + SPACE;
    cursor = target;
  }
  // "Type something" is injected at index optionCount, "Next" at optionCount+1.
  const nextRow = optionCount + 1;
  out += DOWN.repeat(Math.max(0, nextRow - cursor)) + ENTER;
  return out;
}

/** Final Enter on the "✔ Submit → Submit answers" review screen that closes a
 *  MULTI-question AskUserQuestion. Single-question prompts submit on the pick
 *  itself and never reach this screen. */
export const submitAnswersKeys = ENTER;

export interface ChoiceOption {
  label: string;
  desc?: string;
  /** Raw key sequence to pick this option in a SINGLE-select question. Unused
   *  for multi-select (the caller batches the whole selection via
   *  `multiSelectKeys`). */
  keys: string;
}

/** One picker screen (one sub-question). */
export interface ChoiceStep {
  question: string;
  options: ChoiceOption[];
  /** Multi-select questions render checkboxes: Space toggles, "Next" advances,
   *  instead of a single Enter picking-and-advancing. */
  multiSelect: boolean;
  freeText?: boolean;
}

export interface PendingChoice {
  kind: "ask" | "plan" | "codex";
  toolId: string;
  initialStep?: number;
  /** One entry per sub-question. `plan` always has exactly one step. Only a
   *  multi-question (`steps.length > 1`) AskUserQuestion has the trailing
   *  Submit screen — track that in ChatView via the step cursor. */
  steps: ChoiceStep[];
}

/** Server-sent picker, captured from the PreToolUse hook.
 *
 *  The transcript is not a reliable carrier for a question that has not been
 *  answered: claude normally writes the tool_use immediately, but a session on
 *  2026-08-31 stalled its transcript writes for 40 minutes and the whole
 *  assistant turn only landed once the question was answered from the desktop.
 *  For those 40 minutes this screen knew the session was blocked and had no
 *  options to render. The hook fires when the picker appears, so it does not
 *  depend on that write. */
export interface ServerPendingChoice {
  tool: string;
  input: unknown;
  tool_id?: string | null;
  ts?: string;
  step?: number;
}

/** Build a panel from the hook payload. Same parsing as the transcript path —
 *  only the source differs, so the two can never disagree about what a given
 *  tool input means. */
export function pendingChoiceFromServer(
  pc: ServerPendingChoice | null | undefined
): PendingChoice | null {
  if (!pc || !pc.tool) return null;
  // A stable id matters more than a real one: the answer state machine resets
  // whenever `toolId` changes, so an empty string that later flips to the
  // transcript's real id would rewind a half-answered picker to question 1.
  // Older CLIs do not put a tool id in the hook payload, so synthesise one.
  const id = pc.tool_id || `hook:${pc.tool}:${pc.ts ?? ""}`;
  const choice = buildChoice(pc.tool, id, pc.input);
  return choice?.kind === "codex" ? { ...choice, initialStep: pc.step ?? 0 } : choice;
}

export function detectPendingChoice(
  events: TranscriptEvent[]
): PendingChoice | null {
  const answered = new Set<string>();
  for (const e of events) {
    if (e.type === "tool_use_result" && e.pending_resolved !== false) answered.add(e.tool_id);
  }
  let latestTool = -1;
  for (let i = events.length - 1; i >= 0; i--) {
    if (events[i].type === "tool_use_start") { latestTool = i; break; }
  }
  for (let i = events.length - 1; i >= 0; i--) {
    const event = events[i];
    if (event.type === "system_note" && event.text.startsWith("[turn ")) return null;
    if (event.type === "tool_use_start" && !answered.has(event.tool_id)) {
      const choice = buildChoice(event.tool, event.tool_id, event.input);
      if (choice && (choice.kind === "codex" || i === latestTool)) return choice;
    }
  }
  return null;
}

function buildChoice(
  tool: string,
  toolId: string,
  rawInput: unknown
): PendingChoice | null {
  const last = { tool, tool_id: toolId, input: rawInput };
  if (["request_user_input", "request_user_input_async"].includes(tool.split(".").pop() ?? "")) {
    const input = rawInput as { questions?: Array<{
      question?: string; title?: string;
      options?: Array<string | { label?: string; description?: string }>;
    }> } | undefined;
    const steps: ChoiceStep[] = (input?.questions ?? []).map((q) => ({
      question: q.question || q.title || "Your answer",
      multiSelect: false,
      freeText: !q.options?.length,
      // Codex 0.157.1's digit shortcuts select AND advance; its final
      // question submits directly without Claude's extra review screen.
      options: (q.options ?? []).slice(0, 9).map((o, idx) => ({
        label: typeof o === "string" ? o : o.label || `Option ${idx + 1}`,
        desc: typeof o === "string" ? undefined : o.description,
        keys: String(idx + 1),
      })),
    }));
    return steps.length ? { kind: "codex", toolId, steps } : null;
  }
  if (last.tool === "AskUserQuestion") {
    const input = last.input as
      | {
          questions?: Array<{
            question?: string;
            multiSelect?: boolean;
            options?: Array<{ label?: string; description?: string }>;
          }>;
        }
      | undefined;
    // Keep EVERY question with options, not just the first. A single
    // AskUserQuestion routinely bundles 2-4 questions (~43% of real calls),
    // which the CLI presents as consecutive pickers. Dropping all but
    // questions[0] left the user able to answer only the first one — the tool
    // call then stalled forever because the remaining pickers never surfaced.
    const steps: ChoiceStep[] = (input?.questions ?? [])
      .filter((q) => q?.options?.length)
      .map((q) => ({
        question: q.question || "Select an option",
        multiSelect: !!q.multiSelect,
        options: (q.options ?? []).map((o, idx) => ({
          label: o.label || `Option ${idx + 1}`,
          desc: o.description,
          // Each sub-question is a fresh picker whose cursor starts at option
          // 0, so per-step down-to-index navigation is correct.
          keys: arrowSelectKeys(idx),
        })),
      }));
    if (steps.length) {
      return { kind: "ask", toolId: last.tool_id, steps };
    }
  }

  if (last.tool === "ExitPlanMode") {
    return {
      kind: "plan",
      toolId: last.tool_id,
      steps: [
        {
          question: "Approve this plan?",
          multiSelect: false,
          options: [
            { label: "Yes, proceed", keys: arrowSelectKeys(0) },
            { label: "No, keep planning", keys: arrowSelectKeys(1) },
          ],
        },
      ],
    };
  }

  return null;
}

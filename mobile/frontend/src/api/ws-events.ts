// Discriminated union of every message the backend emits on the agent
// conversation WebSocket. Source of truth:
//   - backend/csm/api/agents.py::conversation_stream (WS lifecycle frames)
//   - backend/csm/modules/agent/message_router.py::route_record (per-line events)
//
// Keep this file in sync when the backend adds a new event type.
// Consumers should always narrow via the `type` discriminant.

/** WS envelope frames — produced by the WS handler itself, not the JSONL. */

export interface SessionStatusEvent {
  type: "session_status";
  status: string; // Session.status.value (running, ended, ...)
  external_session_id: string;
  /** Deprecated alias for external_session_id — kept for one release. */
  claude_session_id?: string;
  jsonl_path: string;
  /** Picker the session is blocked on, from the PreToolUse hook. */
  pending_choice?: ServerPendingChoice | null;
}

/**
 * Pushed when the picker a session is blocked on changes.
 *
 * Sourced from the PreToolUse hook, NOT the transcript. An unanswered
 * tool_use only reaches the transcript when claude flushes it, and a session
 * on 2026-08-31 stalled that write for 40 minutes — the chat knew the session
 * was blocked and had no options to show for the whole time. The hook fires
 * when the picker appears.
 */
export interface PendingChoiceEvent {
  type: "pending_choice";
  pending_choice: ServerPendingChoice | null;
  status?: string;
}

export interface ServerPendingChoice {
  tool: string;
  input: unknown;
  tool_id?: string | null;
  ts?: string;
}

export interface HistoryEvent {
  type: "history";
  events: TranscriptEvent[]; // the TAIL of the JSONL history (most recent)
  /** Index of the first event in `events` within the server's full history. */
  offset?: number;
  /** Total event count on the server (events.length when not truncated). */
  total?: number;
  /** True when older events exist before `offset` (load via load_history). */
  truncated?: boolean;
  /**
   * Every human-typed message in the WHOLE transcript, not just the shipped
   * tail — the jump rail is built from this. Without it the rail could only
   * index the loaded window, which on a busy session is the last handful of
   * turns while the topmost dot still looked like the start of the session.
   */
  nodes?: SessionNode[];
  /** Picker the session is blocked on, from the PreToolUse hook. */
  pending_choice?: ServerPendingChoice | null;
}

/** One jump-rail entry. `i` indexes the same array `HistoryEvent.offset` does. */
export interface SessionNode {
  i: number;
  text: string;
  ts?: string;
}

/** An older page of history, prepended in front of what's already shown. */
export interface HistoryPageEvent {
  type: "history_page";
  events: TranscriptEvent[];
  /** Index of the first event in this page within the full history. */
  offset: number;
}

/** Replaces the changed suffix of native history, including streaming text. */
export interface HistoryPatchEvent {
  type: "history_patch";
  events: TranscriptEvent[];
  offset: number;
  total: number;
  nodes: SessionNode[];
}

export interface ErrorEvent {
  type: "error";
  detail: string;
}

/** Per-line events derived from the JSONL by message_router.route_record. */

export interface UserMessageEvent {
  type: "user_message";
  ts: string;
  text: string;
  /** Claude files machine-injected text under role "user" — a skill preamble,
   *  the post-compaction recap, the auto-continue nudge, an SDK- or
   *  cron-driven prompt, the Esc-interrupt marker. The user's role, not the
   *  user's words. Set by message_router from `isMeta` / `isCompactSummary`,
   *  from the `origin.kind` / `promptSource` provenance fields, and from
   *  `interruptedMessageId`. Anything indexing "what I said" — the jump rail,
   *  the composer's resend candidate — must skip these. */
  injected?: boolean;
}

export interface AssistantTextEvent {
  type: "assistant_text";
  ts: string;
  text: string;
}

export interface ToolUseStartEvent {
  type: "tool_use_start";
  ts: string;
  tool: string;
  tool_id: string;
  input: unknown;
}

export interface ToolUseResultEvent {
  type: "tool_use_result";
  ts: string;
  tool_id: string;
  /**
   * Meaningless for a subagent, and deliberately not used as one: all 124
   * synchronous agent results in the local corpus carry is_error=false,
   * including one whose entire content is "There's an issue with the selected
   * model … you may not have access to it".
   */
  ok: boolean | null;
  pending_resolved?: boolean;
  preview: string;
  /**
   * Present only when this result launched a SUBAGENT, whose transcript lives
   * in a separate file the parent never mentions again. Presence is the test —
   * the tool's own name has already changed once (`Task` -> `Agent`).
   */
  agent_id?: string;
  /**
   * Async results are filed the instant the agent is LAUNCHED, so they carry
   * an intention and no stats; sync ones are filed at completion and carry
   * duration and step count. The two payloads share three keys out of nine, so
   * every field below is optional on purpose.
   */
  agent_async?: boolean;
  agent_launch_status?: string;
  /** async only - the caller's one-line description of the job. */
  agent_desc?: string;
  /** async only. */
  agent_model?: string;
  /** sync only. For an async launch the type is on the tool_use side. */
  agent_type?: string;
  /** sync only - no polling needed to render a finished duration. */
  agent_duration_ms?: number;
  /** sync only. */
  agent_tool_count?: number;
}

export interface SystemNoteEvent {
  type: "system_note";
  ts: string;
  text: string;
  /**
   * Set only when the event being reported did NOT succeed (a subagent that
   * was killed, a background command that failed). Absent is the routine case
   * and must stay visually quiet — 96% of these notes are routine, so painting
   * them all in the warning colour is what makes the rare real one invisible.
   */
  level?: "warning";
  /**
   * The tool_use this note answers. For an ASYNC subagent this is the only
   * record in the parent transcript that says it stopped - its tool_result was
   * filed at launch - so the card reads its finished state from here.
   * A background Bash reports through the same envelope, so an id here may
   * well point at a card that is not an agent at all.
   */
  tool_id?: string;
  /** completed | failed | stopped | killed. Carried apart from `text` because
   *  the glyph reads this; parsing it back out of the sentence is how
   *  "[killed]" ends up rendered as success. */
  task_status?: string;
}

/**
 * What each of this session's subagents is doing right now.
 *
 * Nothing else can tell you. A subagent writes into its own file, and its
 * tool_result reaches the parent transcript the instant it is LAUNCHED - so
 * without this frame a 40-minute agent is a card that reported success and
 * then went quiet for 40 minutes.
 *
 * Only sent when something moved.
 */
export interface SubagentProgressEvent {
  type: "subagent_progress";
  agents: Record<string, SubagentState>;
}

export interface SubagentState {
  agent_id: string;
  /**
   * `ended` is read from the shape of the transcript's tail, not from a
   * timeout - inter-record gaps reach 69 minutes, so no threshold both spares
   * a live agent and notices a dead one. It errs late: 0.23% false "ended"
   * against 9.8% false "running", the latter cleaned up by the completion note
   * and by the session ending.
   */
  status: "running" | "ended";
  records: number;
  tools: number;
  started: string;
  updated: string;
  /** The tool_use nothing has answered yet - literally what it is doing. */
  tool?: string;
  tool_arg?: string;
  /** Its closing words, once ended. */
  last_text?: string;
}

/** Fallback text emitted in edge cases by message_router. */
export interface TextEvent {
  type: "text";
  text: string;
}

export type TranscriptEvent =
  | UserMessageEvent
  | AssistantTextEvent
  | ToolUseStartEvent
  | ToolUseResultEvent
  | SystemNoteEvent
  | TextEvent;

export type WSEvent =
  | SessionStatusEvent
  | PendingChoiceEvent
  | HistoryEvent
  | HistoryPageEvent
  | HistoryPatchEvent
  | SubagentProgressEvent
  | ErrorEvent
  | TranscriptEvent;

/** Type guards — cheap runtime narrowing. */
export const isTranscript = (e: WSEvent): e is TranscriptEvent =>
  e.type === "user_message" ||
  e.type === "assistant_text" ||
  e.type === "tool_use_start" ||
  e.type === "tool_use_result" ||
  e.type === "system_note" ||
  e.type === "text";

export const isSessionStatus = (e: WSEvent): e is SessionStatusEvent =>
  e.type === "session_status";

export const isPendingChoice = (e: WSEvent): e is PendingChoiceEvent =>
  e.type === "pending_choice";

export const isHistory = (e: WSEvent): e is HistoryEvent =>
  e.type === "history";

export const isHistoryPage = (e: WSEvent): e is HistoryPageEvent =>
  e.type === "history_page";

export const isSubagentProgress = (e: WSEvent): e is SubagentProgressEvent =>
  e.type === "subagent_progress";

export const isError = (e: WSEvent): e is ErrorEvent => e.type === "error";

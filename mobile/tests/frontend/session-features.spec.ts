import { describe, expect, it } from "vitest";

import {
  supportsStructuredMessages,
  type SessionRow,
} from "../../frontend/src/api/sessions";

function row(values: Partial<SessionRow>): SessionRow {
  return {
    id: "session",
    title: null,
    type: "interactive",
    cwd: "/tmp",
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
    ...values,
  };
}

describe("supportsStructuredMessages", () => {
  it("uses the persisted runtime feature for a new agent", () => {
    expect(supportsStructuredMessages(row({
      agent: "opencode",
      runtime: {
        binding_id: "binding",
        conversation_id: "conversation",
        runtime_epoch: 1,
        profile_id: "acp-v1",
        profile_schema_version: 1,
        control: "acp",
        events: "acp",
        protocol_version: "1",
        features: ["structured_messages"],
      },
    }))).toBe(true);
  });

  it("keeps terminal profiles out of bubble chat", () => {
    expect(supportsStructuredMessages(row({
      agent: "opencode",
      runtime: {
        binding_id: "binding",
        conversation_id: "conversation",
        runtime_epoch: 1,
        profile_id: "terminal-v1",
        profile_schema_version: 1,
        control: "pty",
        events: "none",
        protocol_version: null,
        features: ["raw_terminal"],
      },
    }))).toBe(false);
  });

  it("falls back to Claude and Codex for older servers", () => {
    expect(supportsStructuredMessages(row({ agent: "codex" }))).toBe(true);
    expect(supportsStructuredMessages(row({ agent: "aider" }))).toBe(false);
  });
});

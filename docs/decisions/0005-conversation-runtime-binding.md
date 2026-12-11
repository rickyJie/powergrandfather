# ADR-0005: Conversation identity and composable runtime bindings

**Date**: 2026-09-29
**Status**: Accepted

## Context

CSM originally treated a `Session` as both a logical conversation and one
managed CLI process. That works while Claude/Codex are both controlled through
a PTY and their structured output is recovered from an artifact file. It does
not generalise to ACP:

- resume creates a new managed process but continues the same conversation;
- ACP stdin/stdout is JSON-RPC and cannot also be displayed as a terminal;
- Claude/Codex use PTY for control and artifact files for events, so a single
  mutually-exclusive `runtime_kind` cannot describe the current system;
- replayed history must not create new activity, usage or notifications;
- a permission request id is only meaningful inside one runtime incarnation.

## Decision

Introduce the following identity spine:

```text
Conversation -> RuntimeBinding(epoch) -> Command / SourceUpdate -> Turn / Item
```

- `Conversation` is the stable logical thread. Messages, title and turns belong
  to it.
- the existing `Session` remains one managed process/UI row. A
  `RuntimeBinding` associates that process with a Conversation and persists its
  protocol/profile, external id, epoch and negotiated feature snapshot.
- a resumed Session points to the same Conversation through a new binding.
- one Conversation may have at most one active binding.

Each binding composes orthogonal components:

- `ProcessSupervisor`: start, health, wait, stop and exit status;
- `PromptChannel`: send prompt and cancel turn;
- `EventSource`: artifact, ACP, NDJSON or none;
- `InteractionChannel`: answer permission/elicitation requests;
- optional `TerminalChannel`: attach a human terminal surface.

The persisted profile fixes both axes:

```text
control = pty | acp | ndjson
events  = artifact | acp | ndjson | none
```

Current profiles are therefore PTY+artifact for Claude/Codex and PTY+none for
legacy generic CLIs. New OpenCode/Cursor structured profiles are ACP+ACP;
their classic terminal profiles remain PTY+none.

## Canonical identity rules

- `source_update_id` deduplicates one source delivery. Artifact sources use a
  file identity/cursor; ACP live frames use a binding-local receive sequence.
- `item_id` identifies a user-visible message/tool/plan/interaction.
- `revision` is monotonic for one item.
- `stream_seq` is allocated by CSM after persistence and drives WS resume.
- `turn_id` is the only boundary used for status and completion notification.
- `runtime_epoch` increments for every binding incarnation and rejects stale
  frames/interactions.
- `ingest_mode=historical` materialises history without title, activity,
  unread, notification or usage side effects.

## Compatibility

Migration is conservative and uses persisted evidence only:

- existing Claude/Codex -> `classic-pty-artifact`;
- every other existing Session -> `classic-pty-none`.

An adapter gaining ACP support later never upgrades an existing Session.
Runtime fallback is allowed only before an external session/prompt is created;
after dispatch it would create a second conversation and is forbidden.

The v1 Session/message APIs remain as a compatibility facade. New clients use
the persisted binding feature snapshot, never an agent-name allowlist or the
adapter's current capabilities, to choose their UI surface.

## Security and delivery consequences

- interactions are addressed by a CSM id and atomically compare
  `(binding_id, runtime_epoch, revision, pending)` before replying;
- prompt submission is a durable command ledger keyed by
  `(conversation_id, client_msg_id)`; an uncertain post-dispatch crash is
  `ambiguous` and is never blindly retried;
- notification intents are a transactional outbox keyed by conversation,
  turn, type and channel; external channels remain at-least-once unless they
  accept an idempotency key;
- unmatched source updates are quarantined as bounded, redacted metadata and
  are never assigned by cwd or "most recent" heuristics.

## Consequences

- (+) a standard ACP agent normally needs only a catalogue profile.
- (+) mobile and desktop structured chat share one canonical model.
- (+) resume, replay and crash recovery have explicit identities.
- (+) legacy PTY/artifact behaviour can be wrapped without a rewrite.
- (-) Session is no longer the only top-level identity; API and migrations
  must distinguish logical conversation state from process state.
- (-) SQLite stores a bounded canonical projection in addition to native
  artifacts, so retention, purge and backup must include it.

## Rejected alternatives

- **Parse ANSI/TUI output into messages.** Terminal repaint streams do not
  carry stable message identity and change across CLI versions.
- **One Runtime class per agent.** It conflates PTY control with artifact
  observation and grows the same name-based branches ADR-0004 removed.
- **Infer old profile from current adapter capabilities.** This silently
  changes historical Session behaviour after an upgrade.
- **Use message completion as turn completion.** Tool loops and multi-part
  responses can contain many complete items before the prompt RPC terminates.

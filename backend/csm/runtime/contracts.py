"""Agent-neutral contracts for conversation runtimes.

This module deliberately contains no process, database or protocol code. It is
the dependency-free identity/state contract shared by legacy PTY+artifact and
future ACP/NDJSON implementations.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class ControlKind(StrEnum):
    PTY = "pty"
    ACP = "acp"
    NDJSON = "ndjson"


class EventKind(StrEnum):
    ARTIFACT = "artifact"
    ACP = "acp"
    NDJSON = "ndjson"
    NONE = "none"


class SessionFeature(StrEnum):
    STRUCTURED_MESSAGES = "structured_messages"
    HISTORY = "history"
    LIVE_DELTAS = "live_deltas"
    TOOLS = "tools"
    PLANS = "plans"
    PERMISSION_INTERACTIONS = "interactions.permission"
    ELICITATION_INTERACTIONS = "interactions.elicitation"
    CANCEL_TURN = "cancel_turn"
    RESUME = "resume"
    RAW_TERMINAL = "raw_terminal"
    ATTACHMENT_IMAGE = "attachments.image"
    ATTACHMENT_RESOURCE = "attachments.resource"
    ATTACHMENT_FILE = "attachments.file"
    MODES = "modes"


class IngestMode(StrEnum):
    HISTORICAL = "historical"
    LIVE = "live"


class TurnState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"

    @property
    def terminal(self) -> bool:
        return self in {
            self.COMPLETED,
            self.FAILED,
            self.CANCELLED,
            self.INTERRUPTED,
        }


class ItemPhase(StrEnum):
    PENDING = "pending"
    STREAMING = "streaming"
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class ItemOperation(StrEnum):
    UPSERT = "upsert"
    TOMBSTONE = "tombstone"


class CommandState(StrEnum):
    ACCEPTED = "accepted"
    DISPATCHING = "dispatching"
    DISPATCHED = "dispatched"
    OBSERVED = "observed"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"


class InteractionState(StrEnum):
    PENDING = "pending"
    ANSWERED = "answered"
    DECLINED = "declined"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class RuntimeProfile:
    """A versioned, immutable way to start one kind of managed session."""

    id: str
    label: str
    control: ControlKind
    events: EventKind
    command: tuple[str, ...]
    features: frozenset[SessionFeature] = frozenset()
    recommended: bool = False
    schema_version: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ValueError(f"unsupported runtime profile schema: {self.schema_version}")
        if not self.id or not self.label:
            raise ValueError("runtime profile id and label are required")
        if not self.command or not all(part for part in self.command):
            raise ValueError("runtime profile command cannot be empty")
        if (
            SessionFeature.STRUCTURED_MESSAGES in self.features
            and self.events is EventKind.NONE
        ):
            raise ValueError("structured_messages requires an event source")
        if (
            SessionFeature.RAW_TERMINAL in self.features
            and self.control is not ControlKind.PTY
        ):
            raise ValueError("raw_terminal currently requires PTY control")


@dataclass(frozen=True, slots=True)
class SourceIdentity:
    binding_id: str
    runtime_epoch: int
    source_update_id: str
    ingest_mode: IngestMode

    def __post_init__(self) -> None:
        if not self.binding_id or not self.source_update_id:
            raise ValueError("binding_id and source_update_id are required")
        if self.runtime_epoch < 1:
            raise ValueError("runtime_epoch must be positive")


@dataclass(frozen=True, slots=True)
class ItemMutation:
    conversation_id: str
    item_id: str
    turn_id: str | None
    revision: int
    operation: ItemOperation
    phase: ItemPhase
    kind: str
    role: str | None = None
    scope: str = "root"
    content: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.conversation_id or not self.item_id or not self.kind:
            raise ValueError("conversation_id, item_id and kind are required")
        if self.revision < 1:
            raise ValueError("item revision must be positive")
        if self.operation is ItemOperation.TOMBSTONE and self.content:
            raise ValueError("a tombstone cannot carry content")


TURN_TRANSITIONS: dict[TurnState, frozenset[TurnState]] = {
    TurnState.QUEUED: frozenset({TurnState.RUNNING, TurnState.CANCELLED, TurnState.FAILED}),
    TurnState.RUNNING: frozenset({
        TurnState.COMPLETED,
        TurnState.FAILED,
        TurnState.CANCELLED,
        TurnState.INTERRUPTED,
    }),
    TurnState.COMPLETED: frozenset(),
    TurnState.FAILED: frozenset(),
    TurnState.CANCELLED: frozenset(),
    TurnState.INTERRUPTED: frozenset(),
}


def can_transition_turn(current: TurnState, target: TurnState) -> bool:
    """Return whether a turn transition is monotonic and legal."""

    return target in TURN_TRANSITIONS[current]


def runtime_profile_to_dict(profile: RuntimeProfile) -> dict[str, Any]:
    """Serialize a profile without leaking enum implementation details."""

    return {
        "schema_version": profile.schema_version,
        "id": profile.id,
        "label": profile.label,
        "control": profile.control.value,
        "events": profile.events.value,
        "command": list(profile.command),
        "features": sorted(feature.value for feature in profile.features),
        "recommended": profile.recommended,
    }

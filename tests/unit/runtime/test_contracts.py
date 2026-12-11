from __future__ import annotations

import pytest
from csm.runtime.contracts import (
    ControlKind,
    EventKind,
    IngestMode,
    ItemMutation,
    ItemOperation,
    ItemPhase,
    RuntimeProfile,
    SessionFeature,
    SourceIdentity,
    TurnState,
    can_transition_turn,
    runtime_profile_to_dict,
)


def test_structured_profile_requires_event_source() -> None:
    with pytest.raises(ValueError, match="requires an event source"):
        RuntimeProfile(
            id="broken",
            label="Broken",
            control=ControlKind.PTY,
            events=EventKind.NONE,
            command=("broken",),
            features=frozenset({SessionFeature.STRUCTURED_MESSAGES}),
        )


def test_acp_stdio_is_not_advertised_as_raw_terminal() -> None:
    with pytest.raises(ValueError, match="requires PTY"):
        RuntimeProfile(
            id="acp",
            label="ACP",
            control=ControlKind.ACP,
            events=EventKind.ACP,
            command=("agent", "acp"),
            features=frozenset({SessionFeature.RAW_TERMINAL}),
        )


def test_source_identity_rejects_epoch_zero() -> None:
    with pytest.raises(ValueError, match="positive"):
        SourceIdentity(
            binding_id="binding",
            runtime_epoch=0,
            source_update_id="frame-1",
            ingest_mode=IngestMode.LIVE,
        )


def test_tombstone_cannot_reintroduce_content() -> None:
    with pytest.raises(ValueError, match="cannot carry content"):
        ItemMutation(
            conversation_id="conversation",
            item_id="message",
            turn_id="turn",
            revision=2,
            operation=ItemOperation.TOMBSTONE,
            phase=ItemPhase.COMPLETE,
            kind="message",
            content={"text": "stale"},
        )


def test_terminal_turn_cannot_be_reopened() -> None:
    assert can_transition_turn(TurnState.QUEUED, TurnState.RUNNING)
    assert can_transition_turn(TurnState.RUNNING, TurnState.COMPLETED)
    assert not can_transition_turn(TurnState.COMPLETED, TurnState.RUNNING)


def test_runtime_profile_serializes_stable_wire_values() -> None:
    profile = RuntimeProfile(
        id="acp-v1",
        label="ACP",
        control=ControlKind.ACP,
        events=EventKind.ACP,
        command=("agent", "acp"),
        features=frozenset({SessionFeature.TOOLS, SessionFeature.LIVE_DELTAS}),
        recommended=True,
    )
    assert runtime_profile_to_dict(profile) == {
        "schema_version": 1,
        "id": "acp-v1",
        "label": "ACP",
        "control": "acp",
        "events": "acp",
        "command": ["agent", "acp"],
        "features": ["live_deltas", "tools"],
        "recommended": True,
    }

"""Compatibility profiles for the existing PTY-backed runtime."""
from __future__ import annotations

from csm.backends.base import Capability
from csm.runtime.contracts import (
    ControlKind,
    EventKind,
    RuntimeProfile,
    SessionFeature,
)


def legacy_profile_for_adapter(adapter) -> RuntimeProfile:
    """Freeze current adapter behaviour without opting into a new protocol."""

    event_kind = (
        EventKind.ARTIFACT
        if Capability.TRANSCRIPT in adapter.capabilities
        else EventKind.NONE
    )
    features: set[SessionFeature] = set()
    if Capability.INTERACTIVE_STREAM in adapter.capabilities:
        features.add(SessionFeature.RAW_TERMINAL)
    if Capability.TRANSCRIPT in adapter.capabilities:
        features.update({
            SessionFeature.STRUCTURED_MESSAGES,
            SessionFeature.HISTORY,
            SessionFeature.TOOLS,
            SessionFeature.PLANS,
        })
    if Capability.RESUME_SESSION in adapter.capabilities:
        features.add(SessionFeature.RESUME)

    # Prefer the explicit terminal profile when a catalogue agent has one.
    for profile in getattr(getattr(adapter, "spec", None), "profiles", ()):
        if profile.control is ControlKind.PTY and profile.events is event_kind:
            return profile

    return RuntimeProfile(
        id=f"classic-pty-{event_kind.value}-v1",
        label="Classic terminal",
        control=ControlKind.PTY,
        events=event_kind,
        command=(adapter.name,),
        features=frozenset(features),
    )

"""Verify `build_default_registry()` wires both adapters correctly."""
from __future__ import annotations

from csm.backends import (
    DEFAULT_AGENT_NAME,
    build_default_registry,
)
from csm.backends.base import Capability


def test_default_registry_has_claude_and_codex():
    r = build_default_registry()
    assert "claude" in r
    assert "codex" in r


def test_default_registry_extras_are_all_transcript_less():
    """Anything beyond the two core agents came from the CLI catalogue.

    The count is deliberately NOT asserted: the registry now also holds a
    GenericPtyAdapter per session-only CLI installed on THIS machine, so a
    fixed number would pass or fail on whether the developer happens to have
    aider on their PATH.

    The invariant that actually matters is stronger and machine-independent:
    claude and codex are always present, and every extra is transcript-less.
    A catalogue entry that declared TRANSCRIPT would join EventStream's
    scan_events() fan-out and could double-ingest another adapter's corpus.
    """
    r = build_default_registry()
    for name in r.names():
        if name in {"claude", "codex"}:
            assert Capability.TRANSCRIPT in r.get(name).capabilities
            continue
        assert Capability.TRANSCRIPT not in r.get(name).capabilities, (
            f"catalogue adapter {name!r} must not claim a transcript"
        )
        assert Capability.RESUME_SESSION not in r.get(name).capabilities


def test_default_registry_first_registered_is_default_seed():
    """The DEFAULT_AGENT_NAME (seed value for a fresh UserPreference row)
    must be a name that the default registry actually knows about — else
    a first-run user gets an UnknownAgentError on their first spawn."""
    r = build_default_registry()
    assert DEFAULT_AGENT_NAME in r


def test_default_registry_is_fresh_each_call():
    """Two calls produce two independent registries (no shared state)."""
    r1 = build_default_registry()
    r2 = build_default_registry()
    assert r1 is not r2
    # Adapter instances also independent
    assert r1.get("claude") is not r2.get("claude")

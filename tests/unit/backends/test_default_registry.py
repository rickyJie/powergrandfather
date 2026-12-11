"""Verify `build_default_registry()` wires both adapters correctly."""
from __future__ import annotations

from csm.backends import (
    DEFAULT_AGENT_NAME,
    AdapterRegistry,
    build_catalogue_adapters,
    build_default_registry,
    refresh_catalogue_adapters,
)
from csm.backends.base import Capability
from csm.backends.catalogue import CliSpec, DetectedCli


def test_default_registry_has_claude_and_codex(monkeypatch):
    monkeypatch.delenv("CSM_ENABLE_GEMINI_MOCK", raising=False)
    monkeypatch.setattr("csm.backends.catalogue.resolve_binary", lambda spec: None)
    r = build_default_registry()
    assert set(r.names()) == {"claude", "codex"}


def test_default_registry_extras_are_all_transcript_less(monkeypatch):
    """Anything beyond the two core agents came from the CLI catalogue.

    The count is deliberately NOT asserted: the registry now also holds a
    GenericPtyAdapter per known session-only CLI, so catalogue growth should
    not force this test to change its expected count.

    The invariant that actually matters is stronger and machine-independent:
    claude and codex are always present, and every extra is transcript-less.
    A catalogue entry that declared TRANSCRIPT would join EventStream's
    scan_events() fan-out and could double-ingest another adapter's corpus.
    """
    monkeypatch.delenv("CSM_ENABLE_GEMINI_MOCK", raising=False)
    monkeypatch.setattr(
        "csm.backends.catalogue.resolve_binary", lambda spec: f"/opt/test-clis/{spec.id}",
    )
    r = build_default_registry()
    resumable = set()
    for name in r.names():
        if name in {"claude", "codex"}:
            assert Capability.TRANSCRIPT in r.get(name).capabilities
            continue
        assert Capability.TRANSCRIPT not in r.get(name).capabilities, (
            f"catalogue adapter {name!r} must not claim a transcript"
        )
        if Capability.RESUME_SESSION in r.get(name).capabilities:
            resumable.add(name)
    # Asserted as a set rather than a membership test against a name list: the
    # real invariant is "these CLIs can restore a conversation", and hardcoding
    # which ones was exactly the pattern that made a new adapter require an
    # edit here before its Resume button worked. Adding a resumable CLI means
    # updating this set AND having a reason; silently gaining one does not.
    assert resumable == {"opencode", "cursor-agent", "pi", "dsh"}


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


def test_catalogue_refresh_registers_cli_installed_after_startup(monkeypatch):
    spec = CliSpec(
        id="latecli", label="Late CLI", kind="external",
        bins=("latecli",), argv=("{bin}",),
    )
    monkeypatch.setattr(
        "csm.backends.catalogue.detect_all",
        lambda: [DetectedCli(spec=spec, path=None)],
    )
    assert build_catalogue_adapters() == []

    registry = AdapterRegistry(catalogue_refresh=True)
    monkeypatch.setattr(
        "csm.backends.catalogue.detect_all",
        lambda: [DetectedCli(spec=spec, path="/opt/latecli")],
    )
    assert refresh_catalogue_adapters(registry) == ["latecli"]
    assert registry.get("latecli").probe().installed is True
    assert refresh_catalogue_adapters(registry) == []

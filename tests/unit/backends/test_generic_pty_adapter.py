"""GenericPtyAdapter — the one class behind every catalogue-listed CLI.

The assertions that matter are about what it does NOT claim. A session-only
adapter that accidentally declared a transcript would join EventStream's
scan_events() fan-out; if its artifact glob then overlapped another adapter's
corpus the result is duplicated messages and double-counted usage, and neither
raises. So "declares nothing" is a property worth pinning down, not an
implementation detail.
"""
from __future__ import annotations

from csm.backends.base import Capability
from csm.backends.catalogue import CliSpec
from csm.backends.generic_pty.adapter import GenericPtyAdapter

SPEC = CliSpec(
    id="aider",
    label="Aider",
    kind="external",
    bins=("aider",),
    argv=("{bin}",),
    homepage="https://aider.chat",
    install={"pip": "aider-ai"},
)


def _adapter(**kw) -> GenericPtyAdapter:
    return GenericPtyAdapter(SPEC, **kw)


def test_declares_no_transcript_resume_or_sync():
    caps = _adapter(binary="/usr/bin/aider").capabilities
    assert Capability.TRANSCRIPT not in caps
    assert Capability.RESUME_SESSION not in caps
    assert Capability.SYNC_MEMORY not in caps
    assert Capability.HOOKS not in caps
    assert Capability.PRE_SPAWN_SESSION_ID not in caps
    assert Capability.POST_SPAWN_BIND not in caps


def test_declares_interactive_stream():
    """It IS a PTY you can type into — that much is true and useful."""
    assert Capability.INTERACTIVE_STREAM in _adapter(binary="/usr/bin/aider").capabilities


def test_identity_comes_from_the_spec():
    a = _adapter(binary="/usr/bin/aider")
    assert a.name == "aider"
    assert a.display_name == "Aider"
    assert a.default_argv() == "/usr/bin/aider"


def test_colour_is_stable_across_instances():
    """The badge must not change colour between restarts."""
    assert _adapter(binary="/x").color == _adapter(binary="/y").color


def test_build_argv_uses_the_resolved_binary():
    result = _adapter(binary="/opt/aider").build_argv(base_argv=["aider"], cwd="/repo")
    assert result.argv == ["/opt/aider"]
    # No pre-baked session id: nothing binds a transcript to this row.
    assert result.session_id is None


def test_build_argv_passes_a_foreign_argv_straight_through():
    """`["bash", "-i"]` is the test/dev substitution and must not be rewritten."""
    result = _adapter(binary="/opt/aider").build_argv(base_argv=["bash", "-i"], cwd="/repo")
    assert result.argv == ["bash", "-i"]


def test_build_argv_preserves_a_resolved_terminal_profile_command():
    result = _adapter(binary="/opt/aider").build_argv(
        base_argv=["/opt/aider", "--read-only"], cwd="/repo"
    )
    assert result.argv == ["/opt/aider", "--read-only"]


def test_build_argv_never_appends_the_initial_prompt():
    """Unlike claude/codex, a trailing positional here means nothing known.

    For an unknown CLI the argument could be a file path or a subcommand, and
    guessing wrong both breaks the spawn and leaks the prompt into
    /proc/<pid>/cmdline. SessionManager's PTY-write fallback delivers it.
    """
    result = _adapter(binary="/opt/aider").build_argv(
        base_argv=["aider"], cwd="/repo", initial_prompt="refactor the parser",
    )
    assert result.argv == ["/opt/aider"]
    assert result.prompt_appended is False


def test_probe_reports_not_installed_with_an_install_hint():
    a = GenericPtyAdapter(SPEC, binary=None)
    st = a.probe()
    assert st.installed is False
    assert st.usable is False
    assert "aider" in (st.error or "")
    # The hint is the whole reason the catalogue carries uninstalled entries.
    assert "aider-ai" in (st.error or "")


def test_probe_does_not_guess_at_authentication():
    """Every one of these CLIs authenticates differently.

    Reporting `authenticated=False` on a guess would grey out a working tool in
    the selector, which is worse than letting the spawn be the test.
    """
    st = GenericPtyAdapter(SPEC, binary="/usr/bin/aider").probe()
    assert st.installed is True
    assert st.authenticated is True
    assert st.usable is True


def test_probe_detects_cli_installed_after_adapter_started(tmp_path, monkeypatch):
    """Known catalogue entries stay live across installs without a restart."""
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(empty_path))
    spec = CliSpec(
        id="latecli", label="Late CLI", kind="external",
        bins=("latecli",), argv=("{bin}",),
    )
    adapter = GenericPtyAdapter(spec, binary=None)
    assert adapter.probe().installed is False

    binary = tmp_path / ".latecli" / "bin" / "latecli"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)

    assert adapter.probe().installed is True
    assert adapter.default_argv() == str(binary)


def test_scan_events_is_empty_and_glob_cannot_match_another_adapter():
    a = _adapter(binary="/usr/bin/aider")
    assert a.scan_events() == []
    glob = a.artifact_glob()
    assert ".claude/projects" not in glob
    assert ".codex/sessions" not in glob


def test_flags_schema_states_the_downgrade():
    """The user should read what they lose before picking, not after."""
    blobs = _adapter(binary="/usr/bin/aider").flags_schema()
    assert len(blobs) == 1
    text = blobs[0].text.lower()
    assert "no message stream" in text
    assert "resume" in text

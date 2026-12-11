import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from csm.backends.base import Capability
from csm.backends.catalogue import CliSpec
from csm.backends.opencode.adapter import OpenCodeAdapter
from csm.backends.opencode.events import OpenCodeEvents


@pytest.fixture
def adapter():
    spec = CliSpec(id="opencode", label="OpenCode", kind="external",
                   bins=("opencode",), argv=("{bin}",))
    value = OpenCodeAdapter(spec, binary="/opt/opencode")
    value._prepare_session = Mock(return_value="ses_fresh")
    return value


def test_fresh_terminal_persists_the_explicit_native_identity(adapter):
    result = adapter.build_argv(["opencode", "--model", "vendor/model"], "/repo")
    assert result.argv == ["/opt/opencode", "--model", "vendor/model", "--session", "ses_fresh"]
    assert result.session_id == "ses_fresh"
    adapter._prepare_session.assert_called_once_with("/repo", None, None)
    assert Capability.RESUME_SESSION in adapter.capabilities
    assert Capability.TRANSCRIPT not in adapter.capabilities


def test_resume_validates_and_uses_original_native_identity(adapter):
    adapter._prepare_session.return_value = "ses_original"
    result = adapter.build_argv(["opencode"], "/repo", resume_from="ses_original")
    assert result.argv == ["/opt/opencode", "--session", "ses_original"]
    assert result.session_id == "ses_original"
    adapter._prepare_session.assert_called_once_with("/repo", None, "ses_original")


def test_explicit_identity_is_bound_instead_of_allocating_another(adapter):
    adapter._prepare_session.return_value = "ses_selected"
    result = adapter.build_argv(["opencode", "--session=ses_selected"], "/repo")
    assert result.session_id == "ses_selected"
    assert result.argv == ["/opt/opencode", "--session=ses_selected"]


def test_managed_terminal_adds_observer_without_replacing_existing_plugins(adapter, tmp_path):
    cli_config = tmp_path / "opencode/cli.json"
    cli_config.parent.mkdir()
    cli_config.write_text('{"plugins": ["./local-plugin", {"package": "remote-plugin", "options": {"url": "https://example.test"}},], /* note */}')
    adapter._events = OpenCodeEvents(tmp_path / "opencode.db")
    env = {"XDG_CONFIG_HOME": str(tmp_path), "OPENCODE_CLI_CONFIG_CONTENT": '{"highlights":false}'}
    result = adapter.build_argv(["opencode"], "/repo", spawn_env=env, managed_session_id="first")
    config = json.loads(result.env["OPENCODE_CLI_CONFIG_CONTENT"])
    assert config["highlights"] is False
    assert config["plugins"][:2] == [str(cli_config.parent / "local-plugin"),
                                    {"package": "remote-plugin", "options": {"url": "https://example.test"}}]
    assert Path(config["plugins"][2], "tui.js").is_file()
    assert result.env["CSM_OPENCODE_IDENTITY_FILE"] == str(tmp_path / "csm-identities/first.json")
    assert json.loads(env["OPENCODE_CLI_CONFIG_CONTENT"]) == {"highlights": False}


@pytest.mark.parametrize("args", [["--continue"], ["--fork"], ["--session", "invalid"]])
def test_ambiguous_or_invalid_identity_fails_before_allocation(adapter, args):
    with pytest.raises(ValueError):
        adapter.build_argv(["opencode", *args], "/repo")
    adapter._prepare_session.assert_not_called()


def test_foreign_test_command_does_not_allocate_or_claim_a_native_session(adapter):
    result = adapter.build_argv(["bash", "-i"], "/repo", resume_from="ses_original")
    assert result.argv == ["bash", "-i"]
    assert result.session_id is None
    adapter._prepare_session.assert_not_called()


def test_failed_native_load_never_falls_back_to_a_new_conversation(adapter):
    adapter._prepare_session.side_effect = RuntimeError("history missing")
    with pytest.raises(RuntimeError, match="history missing"):
        adapter.build_argv(["opencode"], "/repo", resume_from="ses_original")
    assert adapter._prepare_session.call_count == 1


# ---- frame_pty_input_sequence: mobile sends reach the TUI's composer ----
# Verified against the real TUI (isolated PTY probe, 2026-11-14): it enables
# bracketed paste (ESC[?2004h) and submits on a bare CR. A raw burst would
# work for single-line text, but the composer is multi-line — a typed \n
# inside a burst submits early, chopping one message into several. Paste
# framing is therefore UNCONDITIONAL, unlike claude's length-triggered split.

def test_every_message_is_pasted_and_submitted_separately(adapter):
    seq = adapter.frame_pty_input_sequence("hello")

    assert seq == [b"\x1b[200~hello\x1b[201~", b"\r"]


def test_embedded_newlines_stay_inside_the_paste_envelope(adapter):
    """A newline in a typed burst is itself a submit; only the envelope keeps
    it a composer line break. Verified end-to-end: a two-line paste lands in
    OpenCode's store as ONE user message with the newline preserved."""
    seq = adapter.frame_pty_input_sequence("line one\nline two")

    assert seq[0] == b"\x1b[200~line one\nline two\x1b[201~"
    assert seq[1] == b"\r"
    # No submit byte may ride inside the envelope.
    assert b"\r" not in seq[0] and b"\n" not in seq[1]

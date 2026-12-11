"""dsh terminal-profile identity binding.

`dsh` cannot be told which session id to use (`--session-id` is accepted and
ignored), so the row is bound to whatever the CLI wrote after spawn. Everything
here is about making that discovery safe rather than merely possible: the file
tree is shared with the ACP profile, so "a file appeared" is necessary but not
sufficient evidence.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from csm.backends.base import Capability
from csm.backends.catalogue import CliSpec
from csm.backends.dsh.adapter import DshAdapter


def _spec(profiles=()) -> CliSpec:
    return CliSpec(
        id="dsh", label="DeepSeek Harness", kind="external",
        bins=("dsh",), argv=("{bin}",), profiles=profiles,
    )


def _write_session(root: Path, sid: str, cwd: str, *, mtime: float | None = None) -> Path:
    sessions = root / "storages" / "session_projcache" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    path = sessions / f"{sid}.json"
    path.write_text(
        json.dumps({"version": 7, "record": {"identity": {"cwd": cwd}}}),
        encoding="utf-8",
    )
    if mtime is not None:
        import os
        os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("DSH_HOME", str(tmp_path))
    a = DshAdapter(_spec(), binary="/usr/bin/dsh")
    # Keep the poller fast; the deadline is what's under test, not the cadence.
    a._POLL_INTERVAL_SEC = 0.01
    return a


def test_declares_post_spawn_bind_but_not_pre_spawn_id(adapter):
    """The two capabilities are mutually exclusive here.

    Claiming PRE_SPAWN_SESSION_ID would put a `--session-id` on the command
    line that dsh silently ignores — the row would then hold a uuid no
    transcript will ever carry.
    """
    assert Capability.POST_SPAWN_BIND in adapter.capabilities
    assert Capability.PRE_SPAWN_SESSION_ID not in adapter.capabilities
    assert Capability.TRANSCRIPT not in adapter.capabilities
    assert adapter.pre_spawn_session_id("/tmp") is None


def test_session_root_honours_dsh_home(tmp_path, monkeypatch):
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "elsewhere"))
    a = DshAdapter(_spec(), binary="/usr/bin/dsh")
    assert a.artifact_root() == tmp_path / "elsewhere"
    assert a.sessions_dir() == (
        tmp_path / "elsewhere" / "storages" / "session_projcache" / "sessions"
    )


def test_session_root_falls_back_to_home(monkeypatch, tmp_path):
    monkeypatch.delenv("DSH_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    a = DshAdapter(_spec(), binary="/usr/bin/dsh")
    assert a.artifact_root() == tmp_path / ".dsh"


def test_binds_a_session_file_that_appeared_after_the_baseline(adapter, tmp_path):
    cwd = str(tmp_path / "ws")
    adapter.prepare_post_spawn_bind("row-1")
    _write_session(tmp_path, "abc", cwd)
    bound = adapter.post_spawn_bind("row-1", cwd)
    assert bound is not None
    assert bound.external_session_id == "abc"
    assert bound.artifact_path is not None
    assert Path(bound.artifact_path).exists()


def test_never_binds_a_file_that_predates_the_spawn(adapter, tmp_path):
    """A pre-existing session that merely GREW belongs to someone else.

    This is the codex-inherited lesson: during the window before the new
    process writes anything, the only changing file in the directory is the
    neighbour still writing. Accepting "changed" instead of "did not exist"
    binds this row to that neighbour's history.
    """
    cwd = str(tmp_path / "ws")
    old = _write_session(tmp_path, "neighbour", cwd)
    adapter.prepare_post_spawn_bind("row-1")
    # The neighbour keeps writing — mtime moves, name does not change.
    time.sleep(0.01)
    old.write_text(
        json.dumps({"version": 7, "record": {"identity": {"cwd": cwd, "extra": 1}}}),
        encoding="utf-8",
    )
    adapter._BIND_TIMEOUT_SEC = 0.15
    assert adapter.post_spawn_bind("row-1", cwd) is None


def test_rejects_a_new_file_from_a_different_workspace(adapter, tmp_path):
    """Two dsh processes in different repos share one sessions directory."""
    cwd = str(tmp_path / "mine")
    adapter.prepare_post_spawn_bind("row-1")
    _write_session(tmp_path, "other-people", str(tmp_path / "theirs"))
    adapter._BIND_TIMEOUT_SEC = 0.15
    assert adapter.post_spawn_bind("row-1", cwd) is None


def test_picks_the_newest_matching_when_several_appear(adapter, tmp_path):
    cwd = str(tmp_path / "ws")
    adapter.prepare_post_spawn_bind("row-1")
    now = time.time()
    _write_session(tmp_path, "older", cwd, mtime=now - 100)
    _write_session(tmp_path, "newer", cwd, mtime=now)
    bound = adapter.post_spawn_bind("row-1", cwd)
    assert bound is not None
    assert bound.external_session_id == "newer"


def test_relative_cwd_is_normalised(adapter, tmp_path, monkeypatch):
    """The session file records an absolute cwd; the caller may pass either."""
    ws = tmp_path / "ws"
    ws.mkdir()
    adapter.prepare_post_spawn_bind("row-1")
    _write_session(tmp_path, "abc", str(ws))
    assert adapter.post_spawn_bind("row-1", str(ws)) is not None


def test_a_half_written_file_does_not_abort_discovery(adapter, tmp_path):
    """The CLI rewrites its session file on every turn; catching one mid-write
    is normal, and the next poll must still find it."""
    cwd = str(tmp_path / "ws")
    adapter.prepare_post_spawn_bind("row-1")
    sessions = tmp_path / "storages" / "session_projcache" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "broken.json").write_text("{not json", encoding="utf-8")
    _write_session(tmp_path, "good", cwd)
    bound = adapter.post_spawn_bind("row-1", cwd)
    assert bound is not None
    assert bound.external_session_id == "good"


def test_baseline_is_dropped_after_one_bind(adapter, tmp_path):
    """A second call must not re-bind from a stale snapshot."""
    cwd = str(tmp_path / "ws")
    adapter.prepare_post_spawn_bind("row-1")
    _write_session(tmp_path, "abc", cwd)
    assert adapter.post_spawn_bind("row-1", cwd) is not None
    adapter._BIND_TIMEOUT_SEC = 0.05
    assert adapter.post_spawn_bind("row-1", cwd) is None


def test_cancel_discards_the_baseline(adapter, tmp_path):
    """A failed spawn must leave nothing that could match a later session."""
    cwd = str(tmp_path / "ws")
    adapter.prepare_post_spawn_bind("row-1")
    adapter.cancel_post_spawn_bind("row-1")
    _write_session(tmp_path, "abc", cwd)
    adapter._BIND_TIMEOUT_SEC = 0.05
    # No baseline means nothing is provably new, so nothing is claimed.
    assert adapter.post_spawn_bind("row-1", cwd) is None


def test_resume_accepts_the_file_it_was_told_to_reopen(adapter, tmp_path):
    """`--resume <id>` rewrites a file that predates the spawn.

    The "did not exist before" rule is what keeps discovery off a neighbour's
    session, so it needs exactly one escape hatch — the id the caller said it
    was resuming — and nothing wider.
    """
    cwd = str(tmp_path / "ws")
    _write_session(tmp_path, "resumed-id", cwd)
    adapter.prepare_post_spawn_bind("row-1", "resumed-id")
    bound = adapter.post_spawn_bind("row-1", cwd)
    assert bound is not None
    assert bound.external_session_id == "resumed-id"


def test_resume_still_refuses_other_preexisting_files(adapter, tmp_path):
    """The escape hatch is one id, not "any existing file"."""
    cwd = str(tmp_path / "ws")
    _write_session(tmp_path, "neighbour", cwd)
    adapter.prepare_post_spawn_bind("row-1", "resumed-id-that-is-absent")
    adapter._BIND_TIMEOUT_SEC = 0.1
    assert adapter.post_spawn_bind("row-1", cwd) is None

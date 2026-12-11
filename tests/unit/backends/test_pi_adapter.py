import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from csm.backends.base import Capability
from csm.backends.catalogue import CliSpec, load_catalogue
from csm.backends.pi.adapter import PiAdapter


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    return PiAdapter(CliSpec(id="pi", label="Pi Agent", kind="external", bins=("pi",), argv=("{bin}",)), binary="/opt/pi")


def test_catalogue_exposes_native_terminal_profile():
    spec = next(s for s in load_catalogue() if s.id == "pi")
    assert spec.profiles[0].id == "terminal-v1"
    assert spec.profiles[0].recommended


def test_fresh_session_has_exact_native_id_and_scoped_extension(adapter, tmp_path):
    managed = str(uuid4())
    r = adapter.build_argv(["pi", "--model", "provider/model"], str(tmp_path), managed_session_id=managed)
    assert str(UUID(r.session_id)) == r.session_id
    assert r.argv[:3] == ["/opt/pi", "--model", "provider/model"]
    assert r.argv[3:5] == ["--session-id", r.session_id]
    assert Path(r.argv[-1]).name == "observer.mjs"
    assert r.env["CSM_PI_SESSION_ID"] == managed
    assert Path(r.env["CSM_PI_EVENTS_FILE"]).stem == managed
    assert Capability.RESUME_SESSION in adapter.capabilities
    assert Capability.EVENTS in adapter.capabilities
    assert Capability.TRANSCRIPT not in adapter.capabilities


def test_resume_selects_exact_existing_file_and_checks_cwd(adapter, tmp_path):
    native = str(uuid4())
    root = adapter.home_dir() / "sessions" / ("--" + str(tmp_path).lstrip("/").replace("/", "-") + "--")
    root.mkdir(parents=True)
    path = root / f"2026-10-20_{native}.jsonl"
    path.write_text(json.dumps({"type": "session", "id": native, "cwd": str(tmp_path)}) + "\n")
    r = adapter.build_argv(["pi"], str(tmp_path), resume_from=native)
    assert r.session_id == native
    assert r.argv[1:3] == ["--session", str(path)]
    path.write_text(json.dumps({"type": "session", "id": native, "cwd": "/other"}) + "\n")
    with pytest.raises(ValueError, match="another working directory"):
        adapter.build_argv(["pi"], str(tmp_path), resume_from=native)


@pytest.mark.parametrize("args", [["-c"], ["--resume"], ["--fork", "some"], ["--no-session"], ["--mode", "rpc"], ["--session-id", "short"]])
def test_ambiguous_or_nonterminal_flags_are_rejected(adapter, tmp_path, args):
    with pytest.raises((ValueError, FileNotFoundError)):
        adapter.build_argv(["pi", *args], str(tmp_path))


def test_missing_resume_never_creates_another_session(adapter, tmp_path):
    with pytest.raises(FileNotFoundError):
        adapter.build_argv(["pi"], str(tmp_path), resume_from=str(uuid4()))


def test_foreign_test_command_is_unchanged(adapter, tmp_path):
    r = adapter.build_argv(["bash", "-i"], str(tmp_path))
    assert r.argv == ["bash", "-i"]
    assert r.session_id is None
    assert not r.env


def test_resume_uses_exact_receipt_for_custom_session_directory(adapter, tmp_path):
    native = str(uuid4())
    custom = tmp_path / "custom"
    custom.mkdir()
    path = custom / f"2026-10-20_{native}.jsonl"
    path.write_text(json.dumps({"type": "session", "id": native, "cwd": str(tmp_path)}) + "\n")
    adapter._root.mkdir(parents=True)
    (adapter._root / f"{uuid4()}.jsonl").write_text(json.dumps({"native": native, "session_file": str(path)}) + "\n")
    r = adapter.build_argv(["pi"], str(tmp_path), resume_from=native)
    assert r.argv[1:3] == ["--session", str(path)]
    path.write_text(json.dumps({"type": "session", "id": str(uuid4()), "cwd": str(tmp_path)}) + "\n")
    with pytest.raises(ValueError, match="UUID does not match"):
        adapter.build_argv(["pi"], str(tmp_path), resume_from=native)

import hashlib
import json
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from csm.backends.catalogue import CliSpec
from csm.backends.cursor_agent.adapter import CursorAgentAdapter
from csm.backends.cursor_agent.hook import record
from csm.backends.registry import AdapterRegistry
from csm.core.event_stream import EventStream
from csm.core.events import EventType
from csm.core.notification_bus import InAppSink, NotificationBus
from csm.models import Base, Notification, Session
from csm.models.session import SessionStatus, SessionType
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("CURSOR_CONFIG_DIR", str(tmp_path / "cursor"))
    return CursorAgentAdapter(CliSpec(id="cursor-agent", label="Cursor Agent", kind="external",
                                      bins=("cursor-agent",), argv=("{bin}",)), binary="/test/cursor-agent")


def store(tmp_path, ident):
    project = hashlib.md5(str(tmp_path).encode(), usedforsecurity=False).hexdigest()
    path = tmp_path / "cursor/chats" / project / ident / "store.db"
    path.parent.mkdir(parents=True)
    path.touch()


def test_fresh_and_resume_have_exact_native_identity_and_idempotent_hooks(adapter, tmp_path, monkeypatch):
    ident = str(uuid4())
    store(tmp_path, ident)
    process = Mock()
    process.communicate.return_value = (ident, None)
    process.poll.return_value = 0
    command = Mock(return_value=process)
    monkeypatch.setattr("csm.backends.cursor_agent.adapter.subprocess.Popen", command)
    home = tmp_path / "cursor"
    (home / "hooks.json").write_text(json.dumps({"version": 1, "hooks": {"stop": [{"command": "user-hook"}]}}))
    user_hooks = (home / "hooks.json").read_bytes()
    result = adapter.build_argv(["cursor-agent"], str(tmp_path))
    assert result.session_id == ident
    assert result.argv[:3] == ["/test/cursor-agent", "--resume", ident]
    assert result.argv[3:] == ["--plugin-dir", str(home / "csm-observer")]
    assert Path(result.env["CSM_CURSOR_EVENTS_FILE"]).stem == ident
    hook_path = home / "csm-observer/hooks/hooks.json"
    before = hook_path.read_bytes()
    resumed = adapter.build_argv(["cursor-agent"], str(tmp_path), resume_from=ident)
    assert resumed.session_id == ident
    assert command.call_count == 1
    assert hook_path.read_bytes() == before
    assert (home / "hooks.json").read_bytes() == user_hooks


@pytest.mark.parametrize("args", [["--continue"], ["--resume"], ["--workspace", "/elsewhere"], ["--print"]])
def test_rejects_ambiguous_native_binding(adapter, tmp_path, args):
    with pytest.raises(ValueError):
        adapter.build_argv(["cursor-agent", *args], str(tmp_path))


def test_missing_resume_never_creates_a_different_chat(adapter, tmp_path, monkeypatch):
    command = Mock()
    monkeypatch.setattr("csm.backends.cursor_agent.adapter.subprocess.Popen", command)
    with pytest.raises(FileNotFoundError):
        adapter.build_argv(["cursor-agent"], str(tmp_path), resume_from=str(uuid4()))
    command.assert_not_called()
    assert adapter.build_argv(["bash", "-i"], str(tmp_path)).env == {}


def test_native_hook_turn_tool_completion_abort_and_replay(adapter, tmp_path):
    ident = str(uuid4())
    path = adapter.artifact_root() / f"{ident}.jsonl"
    body = {"conversation_id": ident, "generation_id": "turn1", "workspace_roots": [str(tmp_path)]}
    record("beforeSubmitPrompt", body, path)
    record("preToolUse", {**body, "tool_name": "Shell", "tool_use_id": "tool1"}, path)
    record("afterAgentResponse", {**body, "text": "最终回复"}, path)
    first = adapter.scan_events()
    assert [e.type for e in first] == [EventType.MESSAGE_USER_SENT, EventType.SESSION_TOOL_PROGRESS]
    record("stop", {**body, "status": "completed"}, path)
    done = adapter.scan_events()[0]
    assert done.type == EventType.MESSAGE_ASSISTANT_DONE
    assert done.payload["assistant_text"] == "最终回复"
    assert done.payload["turn_id"] == "turn1"
    assert not done.payload["aborted"]
    assert adapter.scan_events() == []
    record("stop", {**body, "generation_id": "turn2", "status": "aborted"}, path)
    cancelled = adapter.scan_events()[0]
    assert cancelled.payload["aborted"]
    assert cancelled.payload["assistant_text"] == ""
    record("stop", {**body, "conversation_id": str(uuid4()), "status": "completed"}, path)
    assert adapter.scan_events() == []
    restored = CursorAgentAdapter(adapter.spec, binary="/test/cursor-agent")
    restored.restore(adapter.snapshot())
    assert restored.scan_events() == []


@pytest.mark.asyncio
async def test_native_hooks_to_session_state_and_notification(adapter, tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    stream = EventStream(projects_root=tmp_path, sessionmaker=sm,
                         adapter_registry=AdapterRegistry([adapter]))
    sink = InAppSink()
    bus = NotificationBus(sessionmaker=sm, event_stream=stream, in_app_sink=sink)
    await bus.start()
    ident = str(uuid4())
    path = adapter.artifact_root() / f"{ident}.jsonl"
    body = {"conversation_id": ident, "generation_id": "turn1", "cwd": str(tmp_path)}
    try:
        async with sm() as db:
            db.add(Session(id="cursor-live", cwd=str(tmp_path), agent="cursor-agent",
                           type=SessionType.INTERACTIVE, status=SessionStatus.STARTING,
                           external_session_id=ident))
            await db.commit()
        record("sessionStart", body, path)
        await stream._tick_once()
        async with sm() as db:
            assert (await db.get(Session, "cursor-live")).status == SessionStatus.IDLE
            assert list((await db.execute(select(Notification))).scalars()) == []
        record("beforeSubmitPrompt", body, path)
        record("preToolUse", {**body, "tool_name": "Shell"}, path)
        await stream._tick_once()
        async with sm() as db:
            row = await db.get(Session, "cursor-live")
            assert row.status == SessionStatus.RUNNING
            assert row.current_tool == "Shell"
        record("afterAgentResponse", {**body, "text": "回复完成"}, path)
        record("stop", {**body, "status": "completed"}, path)
        await stream._tick_once()
        await stream._tick_once()
        async with sm() as db:
            row = await db.get(Session, "cursor-live")
            assert row.status == SessionStatus.IDLE
            assert row.current_tool is None
            assert row.last_assistant_msg == "回复完成"
            rows = list((await db.execute(select(Notification))).scalars())
            assert len(rows) == 1
            assert rows[0].session_id == "cursor-live"
            assert rows[0].body == "回复完成"
        record("beforeSubmitPrompt", {**body, "generation_id": "turn2"}, path)
        record("stop", {**body, "generation_id": "turn2", "status": "aborted"}, path)
        await stream._tick_once()
        async with sm() as db:
            assert len(list((await db.execute(select(Notification))).scalars())) == 1
    finally:
        await bus.stop()
        await stream.stop()
        await engine.dispose()

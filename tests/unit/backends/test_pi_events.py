import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from csm.backends.catalogue import CliSpec
from csm.backends.pi.adapter import PiAdapter
from csm.backends.pi.events import PiEvents
from csm.backends.registry import AdapterRegistry
from csm.core.event_stream import EventStream
from csm.core.events import EventType
from csm.models import Base, Session
from csm.models.session import SessionStatus, SessionType
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def context(tmp_path, monkeypatch):
    root = tmp_path / "events"
    root.mkdir()
    monkeypatch.setattr("csm.backends.pi.events.process_start", lambda pid: 1000 if pid == 42 else None)
    monkeypatch.setattr("csm.backends.pi.events.process_ticks", lambda pid: "123")
    monkeypatch.setattr("csm.utils.process_identity.process_start", lambda pid: 1000 if pid == 42 else None)
    owner = {"id": str(uuid4()), "pid": 42, "started": 1000, "cwd": "/repo", "native": str(uuid4())}
    return root, owner


def append(root, owner, event="agent_start", **overrides):
    row = {"managed": owner["id"], "native": owner["native"], "pid": 42,
           "start_ticks": "123", "cwd": "/repo", "ts": "2026-10-20T00:00:00+00:00",
           "event": event, "status": "idle" if event == "agent_end" else "running",
           "turn_id": "turn1", "tool": None, **overrides}
    with (root / f'{owner["id"]}.jsonl').open("a") as output:
        output.write(json.dumps(row) + "\n")


def test_running_tools_completion_and_no_duplicate_reply(context):
    root, owner = context
    reader = PiEvents(root)
    append(root, owner)
    events = reader.scan([owner])
    assert events[0].type == EventType.SESSION_TURN_STARTED
    assert events[-1].payload["pi_state"]["status"] == "running"
    append(root, owner, "tool", tool="bash")
    assert reader.scan([owner])[-1].payload["pi_state"]["tool"] == "bash"
    append(root, owner, "agent_end", assistant_text="done")
    events = reader.scan([owner])
    assert events[0].type == EventType.MESSAGE_ASSISTANT_DONE
    assert events[0].payload["assistant_text"] == "done"
    assert reader.scan([owner])[-1].payload["pi_state"]["status"] == "idle"
    assert len(reader.scan([owner])) == 1  # state recovery, no duplicate notification


def test_restart_baselines_history_but_recovers_state(context):
    root, owner = context
    append(root, owner, "agent_end", assistant_text="old")
    events = PiEvents(root).scan([owner])
    assert len(events) == 1
    assert events[0].payload["pi_state"]["status"] == "idle"


def test_aborted_turn_closes_execution_without_successful_reply(context):
    root, owner = context
    reader = PiEvents(root)
    append(root, owner, "agent_end", aborted=True, assistant_text="partial")
    events = reader.scan([owner])
    assert events[0].type == EventType.MESSAGE_ASSISTANT_DONE
    assert events[0].payload["aborted"] is True
    assert events[0].payload["assistant_text"] == ""
    assert events[-1].payload["pi_state"]["status"] == "idle"


def test_cursor_restore_and_partial_line_do_not_repeat_completion(context):
    root, owner = context
    reader = PiEvents(root)
    append(root, owner, "agent_end", assistant_text="done")
    reader.scan([owner])
    restored = PiEvents(root)
    restored.restore(reader.snapshot())
    path = root / f'{owner["id"]}.jsonl'
    with path.open("a") as output:
        output.write('{"event":')
    events = restored.scan([owner])
    assert len(events) == 1
    assert events[0].payload["pi_state"]["status"] == "idle"


def test_switch_uses_process_receipt_and_ignores_wrong_process(context):
    root, owner = context
    reader = PiEvents(root)
    native = str(uuid4())
    append(root, owner, native=native)
    events = reader.scan([owner])
    assert all(e.session_id == native for e in events)
    append(root, owner, native=native, start_ticks="reused")
    assert reader.scan([owner]) == []


@pytest.mark.asyncio
async def test_real_projection_updates_identity_running_and_idle(context, tmp_path, monkeypatch):
    root, owner = context
    monkeypatch.setenv("CSM_ENABLE_PI", "1")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    adapter = PiAdapter(CliSpec(id="pi", label="Pi Agent", kind="external", bins=("pi",), argv=("{bin}",)), binary="/test/pi")
    adapter._events = PiEvents(root)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'csm.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    es = EventStream(projects_root=tmp_path / "empty", adapter_registry=AdapterRegistry([adapter]), sessionmaker=sm,
                     seed_stale_history_as_idle=False)
    try:
        async with sm() as db:
            db.add(Session(id=owner["id"], cwd="/repo", agent="pi", pid=42,
                           type=SessionType.INTERACTIVE, status=SessionStatus.IDLE,
                           started_at=datetime.fromtimestamp(1000, UTC).replace(tzinfo=None), external_session_id=owner["native"]))
            await db.commit()
        native = str(uuid4())
        append(root, owner, native=native)
        await es._tick_once()
        async with sm() as db:
            row = await db.get(Session, owner["id"])
            assert row.external_session_id == native
            assert row.status == SessionStatus.RUNNING
        append(root, owner, "agent_end", native=native, assistant_text="finished")
        await es._tick_once()
        async with sm() as db:
            row = await db.get(Session, owner["id"])
            assert row.status == SessionStatus.IDLE
            assert row.last_assistant_msg == "finished"
    finally:
        await es.stop()
        await engine.dispose()

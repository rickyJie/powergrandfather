import json
import sqlite3
from datetime import UTC, datetime

import pytest
from csm.backends.catalogue import CliSpec
from csm.backends.opencode.adapter import OpenCodeAdapter
from csm.backends.opencode.events import OpenCodeEvents
from csm.backends.opencode.state import OpenCodeState
from csm.backends.registry import AdapterRegistry
from csm.core.event_stream import EventStream
from csm.core.events import EventType
from csm.core.notification_bus import InAppSink, NotificationBus
from csm.models import Base, Notification, Session
from csm.models.session import SessionStatus, SessionType
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def native(tmp_path, monkeypatch):
    path = tmp_path / "opencode.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE session(id TEXT PRIMARY KEY, directory TEXT, parent_id TEXT);
            CREATE TABLE message(id TEXT PRIMARY KEY, session_id TEXT, time_updated INTEGER, data TEXT);
            CREATE TABLE part(id TEXT PRIMARY KEY, message_id TEXT, time_created INTEGER, data TEXT);
            INSERT INTO session VALUES ('ses_old', '/repo', NULL), ('ses_new', '/repo', NULL),
                                       ('ses_child', '/repo', 'ses_new');
        """)
    monkeypatch.setattr("csm.backends.opencode.state.process_start", lambda pid: 1000 if pid == 42 else None)
    return path


def put(path, session, *, finish=None, completed=None, tool=None):
    data = {"role": "assistant", "parentID": "user1", "time": {"created": 1200000}}
    if finish:
        data["finish"] = finish
    if completed:
        data["time"]["completed"] = completed
    with sqlite3.connect(path) as db:
        db.execute("INSERT OR REPLACE INTO message VALUES (?,?,?,?)", (session, session, 1200000, json.dumps(data)))
        if tool:
            db.execute("INSERT OR REPLACE INTO part VALUES (?,?,?,?)", (session, session, 1200000,
                       json.dumps({"type": "tool", "tool": tool, "state": {"status": "running"}})))


def owner(**kwargs):
    return {"id": "managed", "pid": 42, "cwd": "/repo", "native": "ses_old", "started": 1000, **kwargs}


def write_log(path, tail="", boot=1001):
    log = path.parent / "log/opencode.log"
    log.parent.mkdir(exist_ok=True)
    ts = datetime.fromtimestamp(boot, UTC).isoformat()
    log.write_text(f'timestamp={ts} run=abc message="creating instance" directory=/repo\n'
                   f'timestamp={ts} run=abc message=stream session.id=ses_old small=false mode=primary\n' + tail)
    return log


def test_repairs_inflight_state_without_new_message_updates(native):
    put(native, "ses_old", tool="bash")
    reader = OpenCodeState(native)
    assert reader.scan([owner()])[0]["status"] == "running"
    assert reader.scan([owner()])[0]["tool"] == "bash"
    assert reader.scan([owner(pid=99)]) == []
    assert reader.scan([owner(started=500)]) == []


def test_follows_unique_process_run_and_excludes_subagents(native):
    put(native, "ses_old", finish="stop", completed=1200001)
    put(native, "ses_new", tool="task")
    put(native, "ses_child", tool="bash")
    log = write_log(native, 'timestamp=1970-01-01T00:20:00Z run=abc message=stream session.id=ses_new small=false mode=primary\n'
                    'timestamp=1970-01-01T00:20:01Z run=abc message=stream session.id=ses_child small=false mode=subagent\n')
    reader = OpenCodeState(native)
    assert reader.scan([owner()])[0]["native"] == "ses_new"
    # The updated binding still resolves to the same run on later polls.
    assert reader.scan([owner(native="ses_new")])[0]["native"] == "ses_new"
    with log.open("a") as out:
        out.write('timestamp=1970-01-01T00:20:02Z run=abc message=stream session.id=ses_old small=false mode=primary\n')
    assert reader.scan([owner(native="ses_new")])[0]["status"] == "idle"


def test_wrong_boot_or_child_cannot_rebind(native):
    put(native, "ses_old", finish="stop", completed=1200001)
    put(native, "ses_new", tool="bash")
    put(native, "ses_child", tool="bash")
    line = 'timestamp=1970-01-01T00:20:00Z run=abc message=stream session.id=ses_new small=false mode=primary\n'
    write_log(native, line, boot=900)
    assert OpenCodeState(native).scan([owner()])[0]["native"] == "ses_old"
    write_log(native, line.replace("ses_new", "ses_child"))
    assert OpenCodeState(native).scan([owner()])[0]["native"] == "ses_old"


def test_missing_log_does_not_guess_another_session_in_same_directory(native):
    put(native, "ses_old", finish="stop", completed=1200001)
    put(native, "ses_new", tool="bash")
    assert OpenCodeState(native).scan([owner()])[0]["native"] == "ses_old"


def test_question_is_waiting_input_and_tool_calls_remain_running(native):
    put(native, "ses_old", finish="tool-calls", completed=1200001)
    assert OpenCodeState(native).scan([owner()])[0]["status"] == "running"
    put(native, "ses_old", tool="question")
    assert OpenCodeState(native).scan([owner()])[0]["status"] == "waiting_input"


@pytest.mark.asyncio
async def test_tick_recovers_status_and_switched_identity_without_notifications(native, tmp_path, monkeypatch):
    monkeypatch.setenv("CSM_ENABLE_OPENCODE", "1")
    put(native, "ses_old", finish="stop", completed=1200001)
    put(native, "ses_new", tool="task")
    write_log(native, 'timestamp=1970-01-01T00:20:00Z run=abc message=stream session.id=ses_new small=false mode=primary\n')
    adapter = OpenCodeAdapter(CliSpec(id="opencode", label="OpenCode", kind="external",
                                      bins=("opencode",), argv=("{bin}",)), binary="/test/opencode")
    adapter._events = OpenCodeEvents(native)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'csm.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    es = EventStream(projects_root=tmp_path, adapter_registry=AdapterRegistry([adapter]), sessionmaker=sm,
                     seed_stale_history_as_idle=False)
    seen = []

    async def record(event):
        seen.append(event)

    es.subscribe(list(EventType), record)
    try:
        async with sm() as db:
            db.add(Session(id="managed", cwd="/repo", agent="opencode", pid=42,
                           type=SessionType.INTERACTIVE, status=SessionStatus.IDLE,
                           started_at=datetime.fromtimestamp(1000, UTC).replace(tzinfo=None),
                           external_session_id="ses_old"))
            await db.commit()
        await es._tick_once()  # first attachment skips historical notifications
        async with sm() as db:
            row = await db.get(Session, "managed")
            assert row.external_session_id == "ses_new"
            assert row.status == SessionStatus.RUNNING
            assert row.current_tool == "task"
        assert seen == []  # recovery must not replay history as a new reply
        # Completion is reconciled even after the native cursor is restored.
        put(native, "ses_new", finish="stop", completed=1200002)
        with sqlite3.connect(native) as db:
            db.execute("UPDATE part SET data=? WHERE message_id='ses_new'", (json.dumps({"type": "text", "text": "done"}),))
        await es._tick_once()
        async with sm() as db:
            assert (await db.get(Session, "managed")).status == SessionStatus.IDLE
        assert [event.type for event in seen] == [EventType.MESSAGE_ASSISTANT_DONE]
        await es._tick_once()
        assert len(seen) == 1
        # Switching again and completing before the next poll must retain the
        # real completion event, with its newly proven managed owner.
        with (native.parent / "log/opencode.log").open("a") as out:
            out.write('timestamp=1970-01-01T00:21:00Z run=abc message=stream session.id=ses_old small=false mode=primary\n')
        put(native, "ses_old", finish="stop", completed=1200003)
        await es._tick_once()
        assert len(seen) == 2
        assert seen[-1].payload["csm_session_id"] == "managed"
        async with sm() as db:
            assert (await db.get(Session, "managed")).external_session_id == "ses_old"
    finally:
        await es.stop()
        await engine.dispose()


def test_v2_follows_only_the_matching_terminal_route(native, monkeypatch):
    with sqlite3.connect(native) as db:
        db.executescript("""
            CREATE TABLE session_v2(id TEXT PRIMARY KEY, directory TEXT, parent_id TEXT, time_updated INTEGER);
            CREATE TABLE session_message(session_id TEXT, seq INTEGER, data TEXT);
            INSERT INTO session_v2 VALUES ('ses_First', '/repo', NULL, 1200000),
                ('ses_Second', '/repo', NULL, 1200000), ('ses_New', '/repo', NULL, 1200000),
                ('ses_Child', '/repo', 'ses_New', 1200000), ('ses_Other', '/other', NULL, 1200000);
        """)
    monkeypatch.setattr("csm.backends.opencode.state.process_start", lambda pid: 1000 if pid in (42, 43) else None)
    monkeypatch.setattr("csm.backends.opencode.identity.process_ticks", lambda pid: str(pid * 100))
    monkeypatch.setattr(OpenCodeState, "_shares_v2_service", lambda *args: True, raising=False)
    reader = OpenCodeState(native)
    monkeypatch.setattr(reader, "_v2_runtime", lambda _: {"active": {"ses_New": {}}, "permissions": set(), "pid": 41})
    first = owner(native="ses_First")
    second = owner(id="second", pid=43, native="ses_Second")
    identities = native.parent / "csm-identities"
    identities.mkdir()

    def report(managed, pid, ticks, active):
        (identities / f"{managed}.json").write_text(json.dumps({"managed": managed, "pid": pid,
            "start_ticks": ticks, "native": active, "selected_at": 1100000}))

    report("managed", 42, "4200", "ses_New")
    report("second", 42, "4200", "ses_New")  # a receipt from another terminal
    assert [(row["native"], row["status"]) for row in reader.scan([first, second])] == [
        ("ses_New", "running"), ("ses_Second", "idle"),
    ]
    for pid, ticks, target in [(42, "0", "ses_New"), (42, "4200", "ses_Child"), (42, "4200", "ses_Other")]:
        report("managed", pid, ticks, target)
        assert reader.scan([first])[0]["native"] == "ses_First"


@pytest.mark.asyncio
async def test_v2_switched_terminal_notifies_only_its_new_session(native, monkeypatch, tmp_path):
    monkeypatch.setenv("CSM_ENABLE_OPENCODE", "1")
    with sqlite3.connect(native) as db:
        db.executescript("""
            CREATE TABLE session_v2(id TEXT PRIMARY KEY, directory TEXT, parent_id TEXT, time_updated INTEGER);
            CREATE TABLE session_message(id TEXT PRIMARY KEY, session_id TEXT, type TEXT,
                seq INTEGER, time_created INTEGER, data TEXT);
            INSERT INTO session_v2 VALUES ('ses_First', '/repo', NULL, 1200000),
                ('ses_Second', '/repo', NULL, 1200000), ('ses_New', '/repo', NULL, 1200000),
                ('ses_Ambiguous', '/repo', NULL, 1200000);
        """)
    monkeypatch.setattr("csm.backends.opencode.state.process_start", lambda pid: 1000 if pid in (42, 43) else None)
    monkeypatch.setattr("csm.backends.opencode.identity.process_ticks", lambda _: "500")
    monkeypatch.setattr(OpenCodeState, "_shares_v2_service", lambda *args: True)
    runtime = {"active": {"ses_New": {}}, "permissions": set(), "pid": 41}
    monkeypatch.setattr(OpenCodeState, "_v2_runtime", lambda *args: runtime)
    identities = native.parent / "csm-identities"
    identities.mkdir()
    adapter = OpenCodeAdapter(CliSpec(id="opencode", label="OpenCode", kind="external",
                                      bins=("opencode",), argv=("{bin}",)), binary="/test/opencode")
    adapter._events = OpenCodeEvents(native)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'pgf.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    es = EventStream(projects_root=tmp_path, adapter_registry=AdapterRegistry([adapter]), sessionmaker=sm,
                     seed_stale_history_as_idle=False)
    bus = NotificationBus(sessionmaker=sm, event_stream=es, in_app_sink=InAppSink())

    def turn(native_id, stamp):
        records = [("user", {"text": "question"}),
                   ("assistant", {"finish": "stop", "content": [{"type": "text", "text": "answer"}]}),
                   ("idle", {"outcome": "succeeded"})]
        with sqlite3.connect(native) as db:
            db.executemany("INSERT INTO session_message VALUES(?,?,?,?,?,?)", [
                (f"{native_id}-{stamp}-{seq}", native_id, kind, stamp + seq, stamp + seq, json.dumps(data))
                for seq, (kind, data) in enumerate(records)
            ])

    await bus.start()
    try:
        async with sm() as db:
            for sid, pid, native_id in (("first", 42, "ses_First"), ("second", 43, "ses_Second")):
                db.add(Session(id=sid, agent="opencode", cwd="/repo", pid=pid, title=sid,
                               type=SessionType.INTERACTIVE, status=SessionStatus.IDLE,
                               external_session_id=native_id, started_at=datetime.fromtimestamp(1000, UTC).replace(tzinfo=None)))
            await db.commit()
        await es._tick_once()
        turn("ses_New", 1100000)  # unused historical turn when first selects the conversation
        turn("ses_First", 1199900)  # completion from the route that first just left
        for sid, pid, native_id in (("first", 42, "ses_New"), ("second", 43, "ses_Second")):
            (identities / f"{sid}.json").write_text(json.dumps({"managed": sid, "pid": pid,
                "start_ticks": "500", "native": native_id, "selected_at": 1200000}))
        await es._tick_once()
        async with sm() as db:
            first, second = await db.get(Session, "first"), await db.get(Session, "second")
            assert (first.external_session_id, first.status) == ("ses_New", SessionStatus.RUNNING)
            assert (second.external_session_id, second.status) == ("ses_Second", SessionStatus.IDLE)
            assert (await db.execute(select(Notification))).scalars().all() == []

        runtime["active"].clear()
        turn("ses_New", 1300000)
        await es._tick_once()
        await es._tick_once()
        async with sm() as db:
            notes = (await db.execute(select(Notification))).scalars().all()
            assert [(note.session_id, note.body) for note in notes] == [("first", "answer")]
            assert (await db.get(Session, "first")).status == SessionStatus.IDLE

        for sid, pid in (("first", 42), ("second", 43)):
            (identities / f"{sid}.json").write_text(json.dumps({"managed": sid, "pid": pid,
                "start_ticks": "500", "native": "ses_Ambiguous", "selected_at": 1400000}))
        await es._tick_once()
        async with sm() as db:
            assert (await db.get(Session, "first")).external_session_id == "ses_New"
            assert (await db.get(Session, "second")).external_session_id == "ses_Second"
    finally:
        await bus.stop()
        await es.stop()
        await engine.dispose()

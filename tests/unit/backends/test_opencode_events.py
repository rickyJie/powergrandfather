import json
import sqlite3

import pytest
from csm.backends.catalogue import CliSpec
from csm.backends.opencode.adapter import OpenCodeAdapter
from csm.backends.opencode.events import OpenCodeEvents
from csm.backends.registry import AdapterRegistry
from csm.core.event_stream import EventStream
from csm.core.events import EventType
from csm.core.notification_bus import InAppSink, NotificationBus
from csm.models import Base, Notification, Session
from csm.models.conversation import Conversation, RuntimeBinding
from csm.models.session import SessionStatus, SessionType
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def native(tmp_path):
    path = tmp_path / "opencode.db"
    with sqlite3.connect(path) as db:
        db.executescript("CREATE TABLE session(id TEXT PRIMARY KEY,directory TEXT);"
                         "CREATE TABLE message(id TEXT PRIMARY KEY,session_id TEXT,time_updated INTEGER,data TEXT);"
                         "CREATE TABLE part(id TEXT PRIMARY KEY,message_id TEXT,time_created INTEGER,data TEXT);"
                         "INSERT INTO session VALUES('ses_123','/repo');")
    return path


def message(path, ident, stamp, role="assistant", finish="stop", text="answer", parent="user1", session_id="ses_123"):
    data = {"role": role, "parentID": parent, "time": {"created": stamp}}
    if finish:
        data.update(finish=finish)
        data["time"]["completed"] = stamp
    with sqlite3.connect(path) as db:
        db.execute("INSERT OR REPLACE INTO message VALUES(?,?,?,?)", (ident, session_id, stamp, json.dumps(data)))
        db.execute("INSERT OR REPLACE INTO part VALUES(?,?,?,?)", (ident, ident, stamp, json.dumps({"type": "text", "text": text})))


def test_baseline_tool_calls_streaming_completion_and_restore(native):
    message(native, "old", 100)
    reader = OpenCodeEvents(native)
    assert reader.scan() == []  # attaching/resuming must not notify old replies
    message(native, "user1", 200, role="user", finish=None)
    message(native, "tool", 210, finish="tool-calls")
    message(native, "reply", 220, finish=None)
    assert [e.type for e in reader.scan()] == [EventType.MESSAGE_USER_SENT]
    message(native, "reply", 230, text="完成了")
    events = reader.scan()
    assert len(events) == 1
    assert events[0].type == EventType.MESSAGE_ASSISTANT_DONE
    assert events[0].session_id == "ses_123"
    assert events[0].payload["assistant_text"] == "完成了"
    assert events[0].payload["turn_id"] == "user1"
    restored = OpenCodeEvents(native)
    restored.restore(reader.snapshot())
    assert restored.scan() == []
    message(native, "next", 240, parent="user2")
    assert restored.scan()[0].payload["turn_id"] == "user2"


def test_tied_timestamps_and_missing_database(native, tmp_path):
    reader = OpenCodeEvents(native)
    assert reader.scan() == []
    message(native, "a", 100, parent="u1")
    message(native, "b", 100, parent="u2")
    assert len(reader.scan()) == 2
    message(native, "c", 100, parent="u3")
    assert len(reader.scan()) == 1
    assert reader.scan() == []
    assert OpenCodeEvents(tmp_path / "missing.db").scan() == []


def test_user_metadata_update_after_assistant_does_not_lose_turn_start(native):
    reader = OpenCodeEvents(native)
    assert reader.scan() == []
    message(native, "user1", 100, role="user", finish=None)
    message(native, "tool", 150, finish="tool-calls")
    with sqlite3.connect(native) as db:
        db.execute("UPDATE message SET time_updated=200 WHERE id='user1'")
    assert [e.type for e in reader.scan()] == [EventType.MESSAGE_USER_SENT]
    with sqlite3.connect(native) as db:
        db.execute("UPDATE message SET time_updated=300 WHERE id='user1'")
    assert reader.scan() == []  # metadata must not reopen the same turn


def test_v2_emits_only_after_a_successful_idle_record_and_preserves_cursor(native):
    with sqlite3.connect(native) as db:
        db.executescript("""
            CREATE TABLE session_v2(id TEXT PRIMARY KEY, directory TEXT);
            CREATE TABLE session_message(id TEXT PRIMARY KEY, session_id TEXT, type TEXT,
                seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT);
            INSERT INTO session_v2 VALUES ('ses_123','/repo');
        """)

    def record(mid, kind, seq, when, **data):
        with sqlite3.connect(native) as db:
            db.execute("INSERT INTO session_message VALUES(?,?,?,?,?,?,?)",
                       (mid, "ses_123", kind, seq, when, when, json.dumps(data)))

    record("old-user", "user", 4, 90, text="old")
    record("old-assistant", "assistant", 7, 91, finish="stop", content=[{"type": "text", "text": "old"}])
    record("old-idle", "idle", 9, 100, outcome="succeeded")
    reader = OpenCodeEvents(native)
    reader.restore({str(native): {"offset": 1, "mtime": 1}})  # legacy cursor from 1.x
    assert reader.scan() == []
    record("u1", "user", 10, 110, text="new request")
    record("a1", "assistant", 14, 111, finish="tool-calls")
    record("a2", "assistant", 20, 112, finish="stop", content=[{"type": "text", "text": "done"}])
    assert [e.type for e in reader.scan()] == [EventType.MESSAGE_USER_SENT]
    record("idle1", "idle", 25, 113, outcome="succeeded")
    events = reader.scan()
    assert [(e.type, e.payload["turn_id"], e.payload["assistant_text"]) for e in events] == [
        (EventType.MESSAGE_ASSISTANT_DONE, "u1", "done"),
    ]
    restored = OpenCodeEvents(native)
    restored.restore(reader.snapshot())
    assert restored.scan() == []
    record("u2", "user", 26, 113, text="timestamp tie")
    record("idle2", "idle", 32, 114, outcome="cancelled")
    assert [e.type for e in restored.scan()] == [EventType.MESSAGE_USER_SENT]


@pytest.mark.asyncio
async def test_native_reply_projects_live_resume_owner_and_inapp_notification(native, tmp_path, monkeypatch):
    monkeypatch.setenv("CSM_ENABLE_OPENCODE", "1")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'csm.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    adapter = OpenCodeAdapter(CliSpec(id="opencode", label="OpenCode", kind="external",
                                      bins=("opencode",), argv=("{bin}",)), binary="/test/opencode")
    adapter._events = OpenCodeEvents(native)
    es = EventStream(projects_root=tmp_path, adapter_registry=AdapterRegistry([adapter]),
                     sessionmaker=sm, seed_stale_history_as_idle=False)
    sink = InAppSink()
    bus = NotificationBus(sessionmaker=sm, event_stream=es, in_app_sink=sink)
    from unittest.mock import AsyncMock

    socket = AsyncMock()
    await sink.attach(socket)
    await bus.start()
    try:
        async with sm() as db:
            db.add_all([
                Session(id="123-old", cwd="/repo", title="123", agent="opencode",
                        type=SessionType.INTERACTIVE, status=SessionStatus.EXITED,
                        external_session_id="ses_123", superseded_by="123-live"),
                Session(id="123-live", cwd="/repo", title="123", agent="opencode",
                        type=SessionType.INTERACTIVE, status=SessionStatus.IDLE,
                        external_session_id="ses_123"),
            ])
            await db.commit()
        await es._tick_once()
        message(native, "user1", 100, role="user", finish=None)
        await es._tick_once()
        async with sm() as db:
            assert (await db.get(Session, "123-live")).status == SessionStatus.RUNNING
        message(native, "tool", 110, finish="tool-calls")
        await es._tick_once()
        async with sm() as db:
            assert list((await db.execute(select(Notification))).scalars()) == []
        message(native, "final", 120, text="123 的最终回复")
        await es._tick_once()
        await es._tick_once()
        message(native, "final2", 130, text="第二条回复", parent="user2")
        await es._tick_once()
        async with sm() as db:
            live = await db.get(Session, "123-live")
            old = await db.get(Session, "123-old")
            rows = list((await db.execute(select(Notification))).scalars())
            assert live.status == SessionStatus.IDLE
            assert live.last_assistant_msg == "第二条回复"
            assert old.unread_count == 0
            assert len(rows) == 1
            assert rows[0].session_id == "123-live"
            assert rows[0].body == "第二条回复"
            assert rows[0].title == "2 new messages"
            assert socket.send_text.await_count == 2

        # Mobile ACP already publishes through its structured runtime. Reading
        # the same native database must not produce a second notification.
        async with sm() as db:
            db.add(Conversation(id="mobile"))
            db.add(RuntimeBinding(id="mobile-binding", conversation_id="mobile",
                                  session_id="123-live", runtime_epoch=1,
                                  profile_id="acp-v1", control_kind="acp", event_kind="acp"))
            await db.commit()
        message(native, "mobile-reply", 140, parent="user3")
        await es._tick_once()
        assert socket.send_text.await_count == 2
        with sqlite3.connect(native) as db:
            db.execute("INSERT INTO session VALUES('ses_unmanaged','/repo')")
        async with sm() as db:
            db.add(Session(id="unbound", cwd="/repo", agent="opencode",
                           type=SessionType.INTERACTIVE, status=SessionStatus.IDLE))
            await db.commit()
        message(native, "foreign", 150, session_id="ses_unmanaged")
        await es._tick_once()
        assert socket.send_text.await_count == 2
        async with sm() as db:
            assert (await db.get(Session, "unbound")).external_session_id is None

        # Exercise the real FileState storage format, not only reader.restore.
        es._flush_interval = 0
        await es._flush_file_state()
        adapter._events = OpenCodeEvents(native)
        await es._restore_file_state()
        assert adapter.scan_events() == []
    finally:
        await bus.stop()
        await es.stop()
        await engine.dispose()

"""Batch per-tick adapter projection (backend-review W1).

`_project_adapter_events` must project ALL of a tick's events in ONE
transaction: last-write-wins final state, `csm_session_id` stamped on each
projected event only AFTER the commit is durable, unknown rows skipped, and
non-projectable event types left alone. Previously each event opened its own
session + commit, so a burst of N events was N serialized SQLite writes that
monopolized the single WAL writer and starved interactive writers.
"""
from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from csm.core.event_stream import EventStream
from csm.core.events import Event, EventType
from csm.models import Base, Session
from csm.models.session import SessionStatus, SessionType
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
async def setup():
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    es = EventStream(
        projects_root=Path(tempfile.gettempdir()),
        poll_interval_sec=10.0,
        watchdog_interval_sec=10.0,
        sessionmaker=sm,
    )
    yield es, sm
    await es.stop()
    await engine.dispose()
    os.unlink(db_path)


async def _plant(sm, sid, ext, status=SessionStatus.RUNNING, agent="claude"):
    async with sm() as db:
        db.add(Session(
            id=sid, cwd="/tmp", type=SessionType.INTERACTIVE,
            status=status, external_session_id=ext, agent=agent,
        ))
        await db.commit()


def _ev(t, ext, agent="claude"):
    return Event(
        type=t, ts=datetime.now(UTC), session_id=ext,
        project_path=None, payload={"agent": agent},
    )


async def _get(sm, sid):
    async with sm() as db:
        return await db.get(Session, sid)


async def test_batch_last_write_wins_and_stamps_events(setup):
    """USER_SENT then ASSISTANT_DONE for one session in a single tick → the
    final committed status is IDLE, and every projected event carries the
    resolved csm_session_id (stamped only after the batch commit)."""
    es, sm = setup
    await _plant(sm, "s1", "ext-1", status=SessionStatus.RUNNING)
    events = [
        _ev(EventType.MESSAGE_USER_SENT, "ext-1"),
        _ev(EventType.MESSAGE_ASSISTANT_DONE, "ext-1"),
    ]
    await es._project_adapter_events(events, "claude")
    row = await _get(sm, "s1")
    assert row.status == SessionStatus.IDLE
    assert all(e.payload.get("csm_session_id") == "s1" for e in events)


async def test_batch_projects_multiple_sessions_in_one_tick(setup):
    """Two sessions' events in one tick both land correctly from one commit."""
    es, sm = setup
    await _plant(sm, "s1", "ext-1", status=SessionStatus.RUNNING)
    await _plant(sm, "s2", "ext-2", status=SessionStatus.STARTING)
    events = [
        _ev(EventType.MESSAGE_ASSISTANT_DONE, "ext-1"),
        _ev(EventType.MESSAGE_USER_SENT, "ext-2"),
    ]
    await es._project_adapter_events(events, "claude")
    assert (await _get(sm, "s1")).status == SessionStatus.IDLE
    assert (await _get(sm, "s2")).status == SessionStatus.RUNNING


async def test_batch_skips_unknown_row_but_projects_others(setup):
    """An event whose external id matches no live row is skipped (no stamp),
    while the rest of the tick still commits."""
    es, sm = setup
    await _plant(sm, "s1", "ext-1", status=SessionStatus.RUNNING)
    events = [
        _ev(EventType.MESSAGE_ASSISTANT_DONE, "ext-does-not-exist"),
        _ev(EventType.MESSAGE_ASSISTANT_DONE, "ext-1"),
    ]
    await es._project_adapter_events(events, "claude")
    assert (await _get(sm, "s1")).status == SessionStatus.IDLE
    assert events[0].payload.get("csm_session_id") is None
    assert events[1].payload.get("csm_session_id") == "s1"


async def test_batch_ignores_non_projectable_events(setup):
    """A non-lifecycle event type (e.g. SESSION_CRASHED) is not projected here
    and must not mutate the row status."""
    es, sm = setup
    await _plant(sm, "s1", "ext-1", status=SessionStatus.RUNNING)
    await es._project_adapter_events(
        [_ev(EventType.SESSION_CRASHED, "ext-1")], "claude"
    )
    assert (await _get(sm, "s1")).status == SessionStatus.RUNNING


async def test_cwd_fallback_binds_a_genuinely_unclaimed_id(setup):
    """The fallback still does its job: a live unbound row in that cwd, and an
    id nobody holds, is the post-spawn race it exists for."""
    es, sm = setup
    await _plant(sm, "fresh", None, status=SessionStatus.STARTING)
    ev = Event(
        type=EventType.MESSAGE_USER_SENT,
        ts=datetime.now(UTC),
        session_id="ext-brand-new",
        project_path="/tmp",
        payload={"agent": "claude"},
    )
    await es._project_adapter_events([ev], "claude")
    row = await _get(sm, "fresh")
    assert row.external_session_id == "ext-brand-new"
    assert row.status == SessionStatus.RUNNING


async def test_cwd_fallback_does_not_steal_an_id_a_dead_row_owns(setup):
    """A transcript belongs to one session, live or not.

    The exact-id fast path matches LIVE rows only, so once its owner goes
    orphaned or exited — which a backend restart does to every row while the
    CLI keeps running and keeps writing — its events fall through to the
    cwd rule and get handed to whichever unbound row is newest in that
    directory. That is a session you just created adopting the transcript of
    the one you started yesterday in the same repo.
    """
    es, sm = setup
    await _plant(sm, "owner", "ext-old", status=SessionStatus.ORPHANED)
    await _plant(sm, "fresh", None, status=SessionStatus.STARTING)
    ev = Event(
        type=EventType.MESSAGE_USER_SENT,
        ts=datetime.now(UTC),
        session_id="ext-old",
        project_path="/tmp",
        payload={"agent": "claude"},
    )
    await es._project_adapter_events([ev], "claude")
    fresh = await _get(sm, "fresh")
    assert fresh.external_session_id is None
    assert fresh.status == SessionStatus.STARTING
    assert ev.payload.get("csm_session_id") is None


async def test_codex_clear_rebinds_only_when_live_process_owns_new_rollout(setup, monkeypatch):
    es, sm = setup
    async with sm() as db:
        db.add(Session(
            id="live", cwd="/tmp", type=SessionType.INTERACTIVE,
            status=SessionStatus.IDLE, external_session_id="old-thread",
            rollout_path="/tmp/old-rollout.jsonl", agent="codex", pid=1234,
        ))
        await db.commit()
    monkeypatch.setattr(
        "csm.core.event_stream._process_tree_has_open_file",
        lambda pid, path: pid == 1234 and path == "/tmp/new-rollout.jsonl",
    )
    ev = Event(
        type=EventType.MESSAGE_USER_SENT, ts=datetime.now(UTC),
        session_id="new-thread", project_path="/tmp",
        payload={"agent": "codex", "rollout_path": "/tmp/new-rollout.jsonl"},
    )

    await es._project_adapter_events([ev], "codex")

    row = await _get(sm, "live")
    assert row.external_session_id == "new-thread"
    assert row.rollout_path == "/tmp/new-rollout.jsonl"
    assert row.status == SessionStatus.RUNNING
    assert ev.payload["csm_session_id"] == "live"


@pytest.mark.parametrize('resume', [False, True])
async def test_codex_identity_receipt_binds_without_open_rollout(setup, monkeypatch, resume):
    es, sm = setup
    async with sm() as db:
        db.add(Session(
            id='live', cwd='/tmp', type=SessionType.INTERACTIVE,
            status=SessionStatus.IDLE, external_session_id=None if resume else 'old-thread',
            rollout_path=None if resume else '/tmp/old.jsonl', agent='codex', pid=1234,
        ))
        if resume:
            db.add(Session(id='ended', cwd='/tmp', type=SessionType.INTERACTIVE,
                           status=SessionStatus.EXITED, external_session_id='new-thread', agent='codex'))
        await db.commit()
    monkeypatch.setattr('csm.core.event_stream._process_tree_has_open_file', lambda *a: False)
    monkeypatch.setattr('csm.backends.codex.identity.read_identity', lambda path, pid: {
        'thread_id': 'new-thread', 'rollout_path': '/tmp/new.jsonl',
    })
    event = Event(type=EventType.MESSAGE_USER_SENT, ts=datetime.now(UTC),
                  session_id='new-thread', project_path='/tmp',
                  payload={'agent': 'codex', 'rollout_path': '/tmp/new.jsonl'})
    await es._project_adapter_events([event], 'codex')
    row = await _get(sm, 'live')
    assert row.external_session_id == 'new-thread'
    assert row.rollout_path == '/tmp/new.jsonl'
    assert row.status == SessionStatus.RUNNING
    assert event.payload['csm_session_id'] == 'live'

    # A delayed event from the old thread must never undo the rotation.
    old = Event(type=EventType.MESSAGE_ASSISTANT_DONE, ts=datetime.now(UTC),
                session_id='old-thread', project_path='/tmp',
                payload={'agent': 'codex', 'rollout_path': '/tmp/old.jsonl'})
    await es._project_adapter_events([old], 'codex')
    assert (await _get(sm, 'live')).external_session_id == 'new-thread'
    assert old.payload.get('csm_session_id') is None


async def test_codex_receipt_cannot_steal_active_thread(setup, monkeypatch):
    es, sm = setup
    await _plant(sm, 'owner', 'shared', agent='codex')
    await _plant(sm, 'new', None, agent='codex')
    monkeypatch.setattr('csm.backends.codex.identity.read_identity', lambda path, pid:
                        {'thread_id': 'shared', 'rollout_path': '/tmp/shared.jsonl'} if path.name == 'new' else None)
    ev = Event(type=EventType.MESSAGE_USER_SENT, ts=datetime.now(UTC), session_id='shared',
               project_path='/tmp', payload={'agent': 'codex', 'rollout_path': '/tmp/shared.jsonl'})
    await es._project_adapter_events([ev], 'codex')
    assert (await _get(sm, 'new')).external_session_id is None
    assert (await _get(sm, 'owner')).external_session_id == 'shared'
    assert ev.payload.get('csm_session_id') is None
    assert ev.payload['_projection_deferred'] is True


async def test_codex_pending_identity_replays_event_once_ready(setup, monkeypatch, tmp_path):
    es, sm = setup
    await _plant(sm, 'live', 'old-thread', agent='codex')
    monkeypatch.setenv('CSM_CODEX_HOME', str(tmp_path))
    (tmp_path / 'csm-identities/live').mkdir(parents=True)
    receipt = {'thread_id': 'new-thread', 'rollout_path': '/tmp/new.jsonl'}
    ready = []
    monkeypatch.setattr('csm.backends.codex.identity.read_identity', lambda *args: receipt if ready else None)
    ev = Event(type=EventType.MESSAGE_USER_SENT, ts=datetime.now(UTC), session_id='new-thread',
               project_path='/tmp', payload={'agent': 'codex', 'rollout_path': '/tmp/new.jsonl'})
    await es._project_adapter_events([ev], 'codex')
    assert ev.payload['_projection_deferred'] is True
    assert len(es._unbound_codex_events) == 1
    ready.append(True)
    await es._project_adapter_events([], 'codex')
    assert (await _get(sm, 'live')).external_session_id == 'new-thread'
    assert ev.payload['csm_session_id'] == 'live'
    assert '_projection_deferred' not in ev.payload
    assert not es._unbound_codex_events


async def test_codex_resume_history_is_not_published_as_live(setup, monkeypatch):
    es, sm = setup
    await _plant(sm, 'live', 'old-thread', agent='codex')
    now = datetime.now(UTC)
    monkeypatch.setattr('csm.backends.codex.identity.read_identity', lambda *args: {
        'thread_id': 'new-thread', 'rollout_path': '/tmp/new.jsonl', 'observed_at': now.timestamp(),
    })
    ev = Event(type=EventType.MESSAGE_ASSISTANT_DONE, ts=datetime(2020, 1, 1, tzinfo=UTC),
               session_id='new-thread', project_path='/tmp',
               payload={'agent': 'codex', 'rollout_path': '/tmp/new.jsonl'})
    await es._project_adapter_events([ev], 'codex')
    assert (await _get(sm, 'live')).external_session_id == 'old-thread'
    assert ev.payload['_projection_deferred'] is True
    assert not es._unbound_codex_events


async def test_codex_new_thread_in_other_process_does_not_steal_live_row(setup, monkeypatch):
    es, sm = setup
    async with sm() as db:
        db.add(Session(
            id="live", cwd="/tmp", type=SessionType.INTERACTIVE,
            status=SessionStatus.IDLE, external_session_id="old-thread",
            rollout_path="/tmp/old-rollout.jsonl", agent="codex", pid=1234,
        ))
        await db.commit()
    monkeypatch.setattr(
        "csm.core.event_stream._process_tree_has_open_file",
        lambda pid, path: False,
    )
    ev = Event(
        type=EventType.MESSAGE_USER_SENT, ts=datetime.now(UTC),
        session_id="unrelated-thread", project_path="/tmp",
        payload={"agent": "codex", "rollout_path": "/tmp/other-rollout.jsonl"},
    )

    await es._project_adapter_events([ev], "codex")

    row = await _get(sm, "live")
    assert row.external_session_id == "old-thread"
    assert row.rollout_path == "/tmp/old-rollout.jsonl"
    assert ev.payload.get("csm_session_id") is None

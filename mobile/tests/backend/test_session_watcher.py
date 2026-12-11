"""SessionWatcher — the push that replaced "the phone never refreshes".

Before this existed the mobile session list was fetched exactly ONCE (the
drawer's `onMounted`, inside a `van-popup` that never unmounts) and the chat
header's status came from a single `GET /api/sessions/{sid}` per switch. So a
session going running -> waiting_auth was invisible until you left the chat and
came back. These tests pin the three properties that make the push a fix and
not just a different way to be stale:

  1. it notices a change no matter WHO wrote it (it diffs rows, it does not
     subscribe to EventStream — `current_tool` and `waiting_auth` are written
     by the HTTP hook path, which EventStream never sees);
  2. it is silent when nothing changed, so an idle console costs no bytes;
  3. a session that ENDS is pushed, even though ending removes it from the
     live set the query is scoped to.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from csm.models import Session as SessionModel
from csm.models.base import Base
from csm.models.session import SessionStatus, SessionType
from csm.modules.session_manager.watcher import SessionWatcher
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


class RecordingSink:
    """Stands in for the WS fan-out; keeps every frame it was asked to send."""

    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send(self, payload: dict) -> int:
        self.frames.append(payload)
        return 1

    @property
    def rows(self) -> list[dict]:
        return [row for f in self.frames for row in f["sessions"]]


@pytest_asyncio.fixture
async def sessionmaker_():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _add(sm, sid: str, **over) -> None:
    async with sm() as db:
        db.add(
            SessionModel(
                id=sid,
                cwd="/repo",
                type=SessionType.INTERACTIVE,
                status=over.pop("status", SessionStatus.RUNNING),
                agent="claude",
                **over,
            )
        )
        await db.commit()


async def _set(sm, sid: str, **fields) -> None:
    async with sm() as db:
        row = await db.get(SessionModel, sid)
        for key, value in fields.items():
            setattr(row, key, value)
        await db.commit()


@pytest.mark.asyncio
async def test_priming_does_not_announce_what_the_client_already_has(sessionmaker_):
    # The first tick after a boot must not broadcast every live session as
    # "changed" — the client just fetched them from the list endpoint.
    await _add(sessionmaker_, "s1")
    sink = RecordingSink()
    watcher = SessionWatcher(sessionmaker_, sink, tick_interval_sec=0.01)

    await watcher.start()
    try:
        assert sink.frames == []
    finally:
        await watcher.stop()


@pytest.mark.asyncio
async def test_a_field_written_outside_event_stream_is_still_pushed(sessionmaker_):
    # `current_tool` is set by api/hooks.py, which writes the row directly and
    # never emits an EventStream event. Diffing the row is what catches it.
    await _add(sessionmaker_, "s1")
    sink = RecordingSink()
    watcher = SessionWatcher(sessionmaker_, sink, tick_interval_sec=0.01)
    await watcher.start()
    try:
        await _set(sessionmaker_, "s1", current_tool="Bash: pytest")
        changed = await watcher._collect()
    finally:
        await watcher.stop()

    # The background poll may collect and push the change before the manual
    # collection. Either route must deliver the updated field.
    delivered = [*changed, *sink.rows]
    assert any(r["id"] == "s1" and r["current_tool"] == "Bash: pytest" for r in delivered)


@pytest.mark.asyncio
async def test_an_unchanged_tick_sends_nothing(sessionmaker_):
    await _add(sessionmaker_, "s1")
    sink = RecordingSink()
    watcher = SessionWatcher(sessionmaker_, sink, tick_interval_sec=0.01)
    await watcher.start()
    try:
        assert await watcher._collect() == []
        assert await watcher._collect() == []
    finally:
        await watcher.stop()


@pytest.mark.asyncio
async def test_a_session_that_ends_is_pushed_then_dropped(sessionmaker_):
    # Ending removes the row from the live set the query is scoped to, so
    # without the "plus whatever I was already tracking" clause the client
    # would never learn the session ended — it would sit on `running` forever.
    await _add(sessionmaker_, "s1")
    sink = RecordingSink()
    # This test drives collection manually; the fan-out test below covers
    # the timer. Keep the timer from consuming the terminal transition first.
    watcher = SessionWatcher(sessionmaker_, sink, tick_interval_sec=60)
    await watcher.start()
    try:
        await _set(sessionmaker_, "s1", status=SessionStatus.EXITED)
        first = await watcher._collect()
        assert [r["status"] for r in first] == ["exited"]

        # ...and then stops being tracked, so the query stays live-scoped
        # instead of accumulating every session that ever ran.
        assert "s1" not in watcher._prev
        await _set(sessionmaker_, "s1", title="renamed after death")
        assert await watcher._collect() == []
    finally:
        await watcher.stop()


@pytest.mark.asyncio
async def test_a_session_spawned_after_boot_is_pushed_as_a_usable_row(sessionmaker_):
    # Spawned from the desktop while the phone is open: the client has never
    # seen this id, so the frame has to carry enough to render a drawer row on
    # its own — a partial that merges over nothing must not be a fragment.
    sink = RecordingSink()
    watcher = SessionWatcher(sessionmaker_, sink, tick_interval_sec=0.01)
    await watcher.start()
    try:
        await _add(sessionmaker_, "fresh", title="new one")
        changed = await watcher._collect()
    finally:
        await watcher.stop()

    # The scheduled collector may have delivered the new row already.
    row = next(r for r in [*changed, *sink.rows] if r["id"] == "fresh")
    assert row["id"] == "fresh"
    for field in ("cwd", "type", "agent", "status", "title"):
        assert field in row, f"{field} missing — row is unrenderable on its own"
    # NOT present: pushing it would overwrite a correct True from the detail
    # GET and hide the Resume button.
    assert "jsonl_present" not in row


@pytest.mark.asyncio
async def test_snapshot_is_the_live_set(sessionmaker_):
    # Sent on connect so a socket that was down for two minutes doesn't leave
    # stale rows on screen.
    await _add(sessionmaker_, "live1")
    await _add(sessionmaker_, "dead1", status=SessionStatus.EXITED)
    sink = RecordingSink()
    watcher = SessionWatcher(sessionmaker_, sink, tick_interval_sec=0.01)

    snap = await watcher.snapshot()

    assert {r["id"] for r in snap} == {"live1"}


@pytest.mark.asyncio
async def test_the_loop_actually_fans_out(sessionmaker_):
    # _collect() is exercised directly above; this is the one test that proves
    # the timer wires it to the sink.
    import asyncio

    await _add(sessionmaker_, "s1")
    sink = RecordingSink()
    watcher = SessionWatcher(sessionmaker_, sink, tick_interval_sec=0.01)
    await watcher.start()
    try:
        await _set(sessionmaker_, "s1", status=SessionStatus.WAITING_AUTH)
        for _ in range(100):
            await asyncio.sleep(0.01)
            if sink.frames:
                break
    finally:
        await watcher.stop()

    assert sink.frames, "watcher loop never pushed"
    assert sink.frames[0]["type"] == "session.updated"
    assert sink.rows[0]["status"] == "waiting_auth"

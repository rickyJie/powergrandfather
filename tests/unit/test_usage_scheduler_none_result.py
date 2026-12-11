"""A probe that times out must still leave a row.

`UsagePoller.probe()` returns None on its wall-clock guard, and the persist
block dereferences the result. So the one outcome that most needs recording —
the probe hung — used to raise into the persist handler and write nothing,
leaving a snapshot history that is indistinguishable from a scheduler that
stopped ticking. Observed live 2026-09-07: probes still firing on the
half-hour (the settings-override file kept being rewritten) with no
`usage_snapshot` row for eight hours.
"""
from __future__ import annotations

import os
import tempfile

import pytest
from csm.models import Base, UsageSnapshot
from csm.modules.token.usage_scheduler import UsageScheduler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


class _NullPoller:
    """Stands in for a probe that blew its wall-clock budget."""

    async def probe(self):
        return None


class _CrashingPoller:
    async def probe(self):
        raise RuntimeError("pexpect died")


@pytest.fixture
async def sm():
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()
    os.unlink(db_path)


async def _claude_rows(sm):
    async with sm() as db:
        return list(
            (await db.execute(
                select(UsageSnapshot).where(UsageSnapshot.agent == "claude")
            )).scalars()
        )


@pytest.mark.asyncio
async def test_a_timed_out_probe_records_the_timeout(sm):
    sched = UsageScheduler(poller=_NullPoller(), sessionmaker=sm)
    await sched._probe_claude_once("scheduled")

    rows = await _claude_rows(sm)
    assert len(rows) == 1, "a hung probe left no trace of itself"
    assert "wall-clock timeout" in rows[0].error
    assert rows[0].session_pct is None


@pytest.mark.asyncio
async def test_a_crashed_probe_still_records(sm):
    """The pre-existing crash path — kept honest alongside the None path."""
    sched = UsageScheduler(poller=_CrashingPoller(), sessionmaker=sm)
    await sched._probe_claude_once("scheduled")

    rows = await _claude_rows(sm)
    assert len(rows) == 1
    assert "crash: RuntimeError" in rows[0].error

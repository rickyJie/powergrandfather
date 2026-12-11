"""Memory-store fanout rides the shared sync cadence (2026-09-23).

It used to run on every 60s loop iteration on the argument that it spends
no LLM tokens. True, but the Auto-sync switch — which writes
`tick_interval_* = 0` to every module — then read OFF while memories kept
being delivered. These tests pin the switch actually covering it, and pin
the two exceptions that are deliberate rather than accidental: a disabled
module stops delivery, and a tick lock held by a manual run does not.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from csm.models import Base
from csm.models.sync_common import SyncModule
from csm.models.sync_config import SyncConfig
from csm.modules.sync.orchestrator import SyncOrchestrator
from csm.modules.sync.scheduler import SyncTickScheduler
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


@pytest.fixture
async def sm():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield maker
    finally:
        await engine.dispose()


def _mk_orch(sm):
    reg = MagicMock()
    reg.names = MagicMock(return_value=["claude"])
    svc = MagicMock()
    svc.sync_by_type_id = AsyncMock(return_value=[])
    agent = MagicMock()
    agent.decide = AsyncMock(return_value=(None, {}))
    orch = SyncOrchestrator(sm, reg, svc, agent)
    # The tick itself is not under test here and spawns a real agent path.
    orch.run_tick = AsyncMock(return_value=None)
    return orch


async def _seed(sm, rows: list[dict]):
    async with sm() as db:
        for r in rows:
            db.add(SyncConfig(**r))
        await db.commit()


def _writer():
    w = MagicMock()
    w.push_all = AsyncMock(return_value=[])
    return w


async def _run_one_pass(orch, sm, writer) -> None:
    """Spin the real loop briefly — the gating lives in `_loop`."""
    sched = SyncTickScheduler(orch, sm, loop_sleep_sec=0.02, memory_writer=writer)
    await sched.start()
    await asyncio.sleep(0.12)
    await sched.stop()


DUE = {"enrolled_agents": [], "enabled": True, "tick_interval_minutes": 1}
OFF = {"enrolled_agents": [], "enabled": True, "tick_interval_minutes": 0}


@pytest.mark.asyncio
async def test_auto_sync_off_stops_memory_delivery(sm):
    """Every interval at 0 is exactly what the Auto-sync switch writes."""
    await _seed(sm, [
        {"module": SyncModule.MEMORY.value, **OFF},
        {"module": SyncModule.MEMORY_STORE.value, **OFF},
    ])
    writer = _writer()
    await _run_one_pass(_mk_orch(sm), sm, writer)
    writer.push_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_memory_is_delivered_when_the_tick_is_due(sm):
    await _seed(sm, [
        {"module": SyncModule.MEMORY.value, **DUE},
        {"module": SyncModule.MEMORY_STORE.value, **DUE},
    ])
    writer = _writer()
    await _run_one_pass(_mk_orch(sm), sm, writer)
    writer.push_all.assert_awaited()


@pytest.mark.asyncio
async def test_disabling_only_the_memory_store_module_stops_it(sm):
    """Granular off: the tick still fires for the other modules."""
    await _seed(sm, [
        {"module": SyncModule.MEMORY.value, **DUE},
        {"module": SyncModule.MEMORY_STORE.value,
         "enrolled_agents": [], "enabled": False, "tick_interval_minutes": 1},
    ])
    orch = _mk_orch(sm)
    writer = _writer()
    await _run_one_pass(orch, sm, writer)
    writer.push_all.assert_not_awaited()
    orch.run_tick.assert_awaited()


@pytest.mark.asyncio
async def test_a_manual_tick_in_flight_does_not_swallow_the_fanout(sm):
    """Fanout sits outside the tick lock: it writes files from a table and
    has nothing to race with an agent tick."""
    await _seed(sm, [{"module": SyncModule.MEMORY_STORE.value, **DUE}])
    orch = _mk_orch(sm)
    assert orch.try_acquire_tick()  # hold it, as a manual tick would
    writer = _writer()
    await _run_one_pass(orch, sm, writer)
    writer.push_all.assert_awaited()
    orch.run_tick.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_config_row_still_delivers(sm):
    """A DB that predates the seeding migration must not go quiet."""
    await _seed(sm, [{"module": SyncModule.MEMORY.value, **DUE}])
    writer = _writer()
    await _run_one_pass(_mk_orch(sm), sm, writer)
    writer.push_all.assert_awaited()


@pytest.mark.asyncio
async def test_writer_failure_does_not_stop_the_sync_tick(sm):
    await _seed(sm, [{"module": SyncModule.MEMORY_STORE.value, **DUE}])
    orch = _mk_orch(sm)
    writer = _writer()
    writer.push_all.side_effect = OSError("disk went away")
    await _run_one_pass(orch, sm, writer)
    orch.run_tick.assert_awaited()


def test_memory_store_has_a_capability_mapping():
    """`_module_capability` is a dict lookup — a new module KeyErrors."""
    from csm.backends.base import Capability
    from csm.modules.sync.service import _module_capability

    for m in SyncModule:
        assert isinstance(_module_capability(m), Capability)
    assert _module_capability(SyncModule.MEMORY_STORE) is Capability.MEMORY_STORE


@pytest.mark.asyncio
async def test_a_recent_scheduled_run_suppresses_the_next_round(sm):
    """The interval itself, which every other test here skips.

    `run_tick` is mocked in this file, so no `SyncAgentRun` is ever
    written and `_should_tick_now` always takes its `last is None` early
    return — meaning a regression in the due-at query would let BOTH the
    fanout and the token-spending agent tick fire every 60s with all of
    these still green.
    """
    from csm.models.sync_agent_run import SyncAgentRun
    from csm.utils.time import now_utc_naive

    await _seed(sm, [{"module": SyncModule.MEMORY_STORE.value,
                      "enrolled_agents": [], "enabled": True,
                      "tick_interval_minutes": 60}])
    async with sm() as db:
        db.add(SyncAgentRun(
            ts=now_utc_naive() - timedelta(minutes=5),
            trigger="scheduled", prompt_hash="p", input_state_hash="s",
            input_snapshot_json={},
        ))
        await db.commit()

    orch = _mk_orch(sm)
    writer = _writer()
    await _run_one_pass(orch, sm, writer)
    writer.push_all.assert_not_awaited()
    orch.run_tick.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_overdue_scheduled_run_releases_it(sm):
    """Same setup, past the interval — proves the suppression above is the
    interval and not just 'a run row exists'."""
    from csm.models.sync_agent_run import SyncAgentRun
    from csm.utils.time import now_utc_naive

    await _seed(sm, [{"module": SyncModule.MEMORY_STORE.value,
                      "enrolled_agents": [], "enabled": True,
                      "tick_interval_minutes": 60}])
    async with sm() as db:
        db.add(SyncAgentRun(
            ts=now_utc_naive() - timedelta(minutes=90),
            trigger="scheduled", prompt_hash="p", input_state_hash="s",
            input_snapshot_json={},
        ))
        await db.commit()

    writer = _writer()
    await _run_one_pass(_mk_orch(sm), sm, writer)
    writer.push_all.assert_awaited()

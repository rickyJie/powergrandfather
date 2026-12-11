"""BgJobMonitor — a backgrounded claude keeps its row RUNNING.

Discovery runs against a fake `<claude_home>` shaped like the one observed on
2026-09-24 (`daemon/roster.json` + `jobs/<short>/state.json`) and a fake
`/proc` for liveness; the monitor against an in-memory DB with discovery
stubbed.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from csm.models import Session
from csm.models.base import Base
from csm.models.session import SessionStatus
from csm.modules.session_manager.bg_jobs import BgJob, BgJobMonitor, discover_bg_jobs
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

SID = "16313361-680e-45fb-ab68-a4ed6ed62854"


def _worker(proc: Path, claude: Path, sid: str, repl_pid: int, *, alive=True, **state) -> dict:
    if alive:
        (proc / str(repl_pid)).mkdir(parents=True, exist_ok=True)
    d = claude / "jobs" / sid[:8]
    d.mkdir(parents=True)
    (d / "state.json").write_text(json.dumps({"sessionId": sid, **state}))
    return {"sessionId": sid, "replPid": repl_pid, "cwd": state.get("cwd")}


def _roster(claude: Path, *workers: dict) -> None:
    (claude / "daemon").mkdir(parents=True, exist_ok=True)
    (claude / "daemon" / "roster.json").write_text(
        json.dumps({"workers": {w["sessionId"][:8]: w for w in workers}})
    )


@pytest.fixture
def dirs(tmp_path):
    return tmp_path / "proc", tmp_path / "claude"


def test_discovers_live_workers_from_roster(dirs):
    proc, claude = dirs
    _roster(claude, _worker(proc, claude, SID, 300, state="working", detail="training", cwd="/data/x"))
    assert discover_bg_jobs(proc=proc, claude_dir=claude) == [
        BgJob(SID, "working", "training", "/data/x")
    ]


def test_dead_worker_is_ignored_even_if_state_says_working(dirs):
    proc, claude = dirs
    _roster(claude, _worker(proc, claude, SID, 300, alive=False, state="working", cwd="/data/x"))
    assert discover_bg_jobs(proc=proc, claude_dir=claude) == []


def test_missing_or_garbled_files_are_no_opinion(dirs):
    proc, claude = dirs
    assert discover_bg_jobs(proc=proc, claude_dir=claude) == []
    (claude / "daemon").mkdir(parents=True)
    (claude / "daemon" / "roster.json").write_text("{not json")
    assert discover_bg_jobs(proc=proc, claude_dir=claude) == []


def test_state_for_another_session_id_is_rejected(dirs):
    proc, claude = dirs
    w = _worker(proc, claude, SID, 300, state="working", cwd="/data/x")
    (claude / "jobs" / SID[:8] / "state.json").write_text(
        json.dumps({"sessionId": SID[:8] + "-other", "state": "working", "cwd": "/data/x"})
    )
    _roster(claude, w)
    assert discover_bg_jobs(proc=proc, claude_dir=claude) == []


@pytest.fixture
async def sm():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _row(sm, sid: str, cwd: str = "/data/x", status=SessionStatus.IDLE, tool=None, pid=100):
    async with sm() as db:
        db.add(Session(id=sid, cwd=cwd, status=status, current_tool=tool, pid=pid, agent="claude"))
        await db.commit()


async def _get(sm, sid: str) -> Session:
    async with sm() as db:
        return await db.get(Session, sid)


def _jobs(*jobs):
    box = list(jobs)
    return box, (lambda: list(box))


async def test_working_job_promotes_idle_row_then_releases_it(sm):
    await _row(sm, "a")
    box, discover = _jobs(BgJob(SID, "working", "training", "/data/x"))
    mon = BgJobMonitor(sm, discover=discover)

    await mon.tick()
    row = await _get(sm, "a")
    assert row.status == SessionStatus.RUNNING
    assert row.current_tool == "Background: training"

    box[:] = [BgJob(SID, "done", "finished", "/data/x")]
    await mon.tick()
    row = await _get(sm, "a")
    assert row.status == SessionStatus.IDLE
    assert row.current_tool is None


async def test_ambiguous_cwd_is_skipped(sm):
    await _row(sm, "a")
    await _row(sm, "b", pid=101)
    _, discover = _jobs(BgJob(SID, "working", "t", "/data/x"))
    await BgJobMonitor(sm, discover=discover).tick()
    assert (await _get(sm, "a")).status == SessionStatus.IDLE
    assert (await _get(sm, "b")).status == SessionStatus.IDLE


async def test_job_in_other_cwd_is_not_attributed(sm):
    await _row(sm, "a")
    _, discover = _jobs(BgJob(SID, "working", "t", "/data/elsewhere"))
    await BgJobMonitor(sm, discover=discover).tick()
    assert (await _get(sm, "a")).status == SessionStatus.IDLE


async def test_does_not_override_waiting_auth(sm):
    await _row(sm, "a", status=SessionStatus.WAITING_AUTH)
    _, discover = _jobs(BgJob(SID, "working", "t", "/data/x"))
    await BgJobMonitor(sm, discover=discover).tick()
    assert (await _get(sm, "a")).status == SessionStatus.WAITING_AUTH


async def test_hook_owned_running_row_is_not_demoted(sm):
    # Foreground claude is mid-tool (hook wrote current_tool); no bg job.
    await _row(sm, "a", status=SessionStatus.RUNNING, tool="Bash: ls")
    _, discover = _jobs()
    await BgJobMonitor(sm, discover=discover).tick()
    row = await _get(sm, "a")
    assert row.status == SessionStatus.RUNNING
    assert row.current_tool == "Bash: ls"

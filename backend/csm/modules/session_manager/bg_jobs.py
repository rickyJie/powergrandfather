"""BgJobMonitor — keep a row RUNNING while its backgrounded claude works.

WHY THIS EXISTS
---------------
Claude Code can background a conversation ("Backgrounding after the current
tool finishes…"). The work then moves to a process the Claude **daemon**
spawns (`claude bg-pty-host … -- <claude> --session-id <uuid>`), which is NOT
the process CSM launched: it gets none of the `--settings` hooks CSM injects,
and it writes a fresh transcript no row is bound to. Both status channels go
dark, so the row sits at whatever the last hook said — IDLE, rendered as
"waiting for input" — for as long as the background job runs (observed: a VLM
training session, 23 hours).

Claude keeps its own record of each such job at
`<claude_home>/jobs/<short-id>/state.json` (`state: "working" | "done" | …`).
That file is undocumented, so every read here is best-effort: anything
missing or unexpected means "no opinion", and the row keeps its current state.

ATTRIBUTION
-----------
The daemon is machine-wide — one instance, parented by whichever claude
started it first, serving backgrounded jobs from every directory, including
ones started from a plain terminal. Nothing in the roster says which claude
backgrounded a job, so a job is attributed to a row only when its `cwd`
matches exactly one live claude row. Two live rows in the same directory → ambiguous → skipped: showing idle
is the old behaviour, showing the wrong session as busy is a new bug.

Jobs are found through the daemon's own `<claude_home>/daemon/roster.json`
(session id, cwd, pid per worker), not by walking `/proc`: a job can be
started from a pre-warmed spare whose command line carries no session id, so
the process tree cannot name it. Two small file reads per job per tick.

Since 2026-09-24 CSM spawns claude with background mode disabled unless the
session opted in (`Session.allow_background`), so this only matters for those
sessions and for rows spawned before that change.

WRITE OWNERSHIP
---------------
Promotion writes `status=RUNNING` and a `current_tool` label. Demotion (job
no longer working) only happens while `current_tool` still carries that exact
label: any hook or transcript write that touched the row since then has
replaced it, and that writer now owns the state.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select

from csm.backends.claude.adapter import ClaudeAdapter
from csm.core.paths import claude_home
from csm.models import Session
from csm.models.session import SessionStatus

log = logging.getLogger(__name__)

_LABEL_PREFIX = "Background: "
_PROMOTABLE = (SessionStatus.IDLE, SessionStatus.WAITING_INPUT)
_LIVE = (
    SessionStatus.STARTING,
    SessionStatus.RUNNING,
    SessionStatus.IDLE,
    SessionStatus.WAITING_INPUT,
    SessionStatus.WAITING_AUTH,
)


@dataclass(frozen=True)
class BgJob:
    session_id: str
    state: str
    detail: str
    cwd: str


def _alive(pid: object, proc: Path) -> bool:
    try:
        return (proc / str(int(pid))).is_dir()
    except (TypeError, ValueError):
        return False


def _read_state(session_id: str, jobs_dir: Path) -> BgJob | None:
    try:
        data = json.loads((jobs_dir / session_id[:8] / "state.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("sessionId") != session_id:
        return None
    state, cwd = data.get("state"), data.get("cwd")
    if not isinstance(state, str) or not isinstance(cwd, str):
        return None
    detail = data.get("detail")
    return BgJob(session_id, state, detail if isinstance(detail, str) else "", cwd)


def discover_bg_jobs(
    *,
    proc: Path = Path("/proc"),
    claude_dir: Path | None = None,
) -> list[BgJob]:
    """Every background job the Claude daemon lists as having a live process."""
    claude_dir = claude_dir if claude_dir is not None else claude_home()
    try:
        roster = json.loads((claude_dir / "daemon" / "roster.json").read_text())
        workers = roster["workers"].values()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []
    jobs: list[BgJob] = []
    for w in workers:
        if not isinstance(w, dict) or not isinstance(w.get("sessionId"), str):
            continue
        # The roster can outlive a crashed worker; its state.json would then
        # say "working" forever. The claude process itself is the liveness.
        if not _alive(w.get("replPid"), proc):
            continue
        job = _read_state(w["sessionId"], claude_dir / "jobs")
        if job is not None:
            jobs.append(job)
    return jobs


def _norm(path: str) -> str:
    return os.path.normpath(path)


class BgJobMonitor:
    """Poll background jobs and reflect "working" onto their owning row."""

    def __init__(self, sessionmaker, tick_interval_sec: float = 2.0, discover=discover_bg_jobs) -> None:
        self._sm = sessionmaker
        self._discover = discover
        self._interval = tick_interval_sec
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("bg job monitor: task raised on stop")
        self._task = None

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("bg job monitor tick failed")

    async def tick(self) -> None:
        stmt = select(Session).where(
            Session.status.in_(_LIVE), Session.agent == ClaudeAdapter.name, Session.pid.is_not(None)
        )
        async with self._sm() as db:
            if not (await db.execute(stmt.limit(1))).first():
                return
        # File reads outside any DB session, so the read-modify-write below is
        # a few statements wide and a concurrent hook write can't fall into it.
        jobs = await asyncio.to_thread(self._discover)

        async with self._sm() as db:
            rows = list((await db.execute(stmt)).scalars().all())
            by_cwd: dict[str, list[Session]] = {}
            for row in rows:
                by_cwd.setdefault(_norm(row.cwd), []).append(row)
            working: dict[str, BgJob] = {}
            for job in jobs:
                owners = by_cwd.get(_norm(job.cwd), [])
                if len(owners) == 1 and job.state == "working":
                    working.setdefault(owners[0].id, job)

            dirty = False
            for row in rows:
                job = working.get(row.id)
                ours = (row.current_tool or "").startswith(_LABEL_PREFIX)
                if job is not None:
                    label = (_LABEL_PREFIX + (job.detail or "working"))[:200]
                    if row.status in _PROMOTABLE or (row.status == SessionStatus.RUNNING and ours):
                        if row.status != SessionStatus.RUNNING or row.current_tool != label:
                            row.status = SessionStatus.RUNNING
                            row.current_tool = label
                            dirty = True
                elif ours and row.status == SessionStatus.RUNNING:
                    row.status = SessionStatus.IDLE
                    row.current_tool = None
                    dirty = True
            if dirty:
                await db.commit()

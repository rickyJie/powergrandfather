"""SQLite health guard: header pre-flight, automatic backups, self-heal restore.

Why this exists (2026-11-21 incident): `csm.db` was twice found corrupted with
terminal-stream bytes interleaved between real pages (2026-11-07 and
2026-11-21, identical signature — the file header replaced by mouse/SGR
escape sequences). Because a long-running backend keeps serving from its page
cache, the damage only surfaces on the NEXT restart, where alembic dies with
the cryptic `file is not a database`. The `backups/` directory was empty both
times — the backup API existed but nothing invoked it — so recovery had to be
forensic page-splicing instead of a restore.

This module closes all three gaps:

1. `preflight()` — cheap header check for the start scripts. On a bad header
   it auto-restores the newest auto backup (keeping the corrupt file aside as
   evidence) so a restart self-heals instead of wedging.
2. `DbGuardWorker` — lifespan task that takes an online backup once after
   boot and then every `auto_backup_interval_sec`, pruning to
   `auto_backup_keep` copies.
3. `sqlite_online_backup()` — the concurrency-safe copy primitive (shared
   with the on-demand backup API).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from csm.config import settings
from csm.core.single_instance import DbInstanceLock, SingleInstanceError

log = logging.getLogger(__name__)

SQLITE_MAGIC = b"SQLite format 3\x00"

_AUTO_PREFIX = "csm-auto-"
_AUTO_SUFFIX = ".db"


def backup_dir() -> Path:
    return settings.project_root / "backups"


def header_ok(db_path: Path | None = None) -> bool:
    """True if the file starts with the SQLite magic header."""
    path = db_path or settings.resolved_db_path()
    try:
        with open(path, "rb") as f:
            return f.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def sqlite_online_backup(src: Path, dst: Path) -> None:
    """Copy a SQLite DB using the online backup API.

    Safe while other connections (this process or elsewhere) are actively
    writing — SQLite's backup API handles the concurrency. Uses plain
    sqlite3 connections: the backup API is a C-level routine.
    """
    with (
        closing(sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True)) as src_conn,
        closing(sqlite3.connect(str(dst))) as dst_conn,
    ):
        src_conn.backup(dst_conn)


def _backup_candidates() -> list[Path]:
    return sorted(backup_dir().glob(f"{_AUTO_PREFIX}*{_AUTO_SUFFIX}"), reverse=True)


def _copy_to_temp(src: Path, directory: Path, *, check: bool = False) -> Path:
    fd, name = tempfile.mkstemp(prefix=".csm-db-copy-", dir=directory)
    os.close(fd)
    target = Path(name)
    try:
        sqlite_online_backup(src, target)
        if check:
            with closing(sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                    raise sqlite3.DatabaseError("SQLite quick check failed")
        return target
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def make_auto_backup() -> Path | None:
    """Take one online backup now. Returns the backup path (None on skip/fail).

    Skips when the live db is missing/short — a fresh or test database has
    nothing worth protecting, and a 4 KB file that fails mid-copy would leave
    a misleading "backup" behind.
    """
    db_path = settings.resolved_db_path()
    try:
        if not db_path.is_file() or db_path.stat().st_size < 65536:
            return None
        if not header_ok(db_path):
            log.error(
                "db_guard: refusing to back up %s — header is not SQLite "
                "(corruption?); not overwriting a possibly-good backup set",
                db_path,
            )
            return None
        dst_dir = backup_dir()
        dst_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        dst = dst_dir / f"{_AUTO_PREFIX}{ts}{_AUTO_SUFFIX}"
        temp = _copy_to_temp(db_path, dst_dir)
        try:
            os.replace(temp, dst)
        finally:
            temp.unlink(missing_ok=True)
        log.info("db_guard: auto backup → %s", dst)
        prune_auto_backups()
        return dst
    except Exception:
        log.exception("db_guard: auto backup failed")
        return None


def prune_auto_backups(keep: int | None = None) -> None:
    n = keep if keep is not None else settings.auto_backup_keep
    d = backup_dir()
    if not d.is_dir() or n <= 0:
        return
    for old in sorted(d.glob(f"{_AUTO_PREFIX}*{_AUTO_SUFFIX}"))[:-n]:
        try:
            old.unlink()
        except OSError:
            log.warning("db_guard: could not prune old backup %s", old)


def preflight() -> int:
    """Start-script gate. Returns 0 when the db is usable (or was restored).

    On a bad header: keeps the corrupt file as `csm.db.corrupt-<ts>` evidence,
    restores the newest auto backup, and reports what it did. Exit code 1
    means "do not start" — the caller should surface the message.
    """
    db_path = settings.resolved_db_path()
    if not db_path.exists():
        print(f"[db_guard] {db_path} does not exist — alembic will create it")
        return 0
    if header_ok(db_path):
        return 0

    lock = DbInstanceLock(db_path)
    try:
        lock.acquire(timeout=0)
    except SingleInstanceError:
        print(f"[db_guard] {db_path} has a live owner; recovery skipped", flush=True)
        return 1
    try:
        if header_ok(db_path):
            return 0
        return _restore(db_path)
    finally:
        lock.release()


def _restore(db_path: Path) -> int:
    for candidate in _backup_candidates():
        try:
            temp = _copy_to_temp(candidate, db_path.parent, check=True)
        except sqlite3.DatabaseError:
            log.warning("db_guard: skipping invalid backup %s", candidate.name)
            continue
        try:
            ts = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            evidence = db_path.with_name(f"{db_path.name}.corrupt-{ts}")
            os.link(db_path, evidence)
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = db_path.with_name(db_path.name + suffix)
                if sidecar.exists():
                    os.replace(sidecar, evidence.with_name(evidence.name + suffix))
            os.replace(temp, db_path)
        finally:
            temp.unlink(missing_ok=True)
        print(f"[db_guard] restored {candidate.name}; corrupt copy kept as {evidence.name}", flush=True)
        return 0
    print("[db_guard] no usable auto backup; see docs/known_issues.md for recovery", flush=True)
    return 1


class DbGuardWorker:
    """Lifespan-managed periodic backup loop.

    First backup fires shortly after boot (delayed so it never competes with
    startup I/O), then every interval. Disabled entirely when
    `CSM_AUTO_BACKUP_ENABLED=0` or when the test harness marker
    `CSM_SKIP_DB_LOCK=1` is set (integration tests reuse project_root and
    must not write real backups).
    """

    def __init__(
        self,
        interval_sec: float | None = None,
        first_delay_sec: float = 120.0,
    ) -> None:
        self._interval = (
            interval_sec if interval_sec is not None
            else settings.auto_backup_interval_sec
        )
        self._first_delay = first_delay_sec
        self._task: asyncio.Task | None = None
        self._stopping = False

    @property
    def enabled(self) -> bool:
        if os.environ.get("CSM_SKIP_DB_LOCK") == "1":
            return False
        return bool(settings.auto_backup_enabled)

    async def start(self) -> None:
        if not self.enabled:
            log.info("db_guard: automatic backups disabled")
            return
        self._stopping = False
        self._task = asyncio.create_task(self._run(), name="csm-db-guard")

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        await asyncio.sleep(self._first_delay)
        while not self._stopping:
            await asyncio.to_thread(make_auto_backup)
            # Sleep in slices so stop() stays responsive on long intervals.
            deadline = time.monotonic() + self._interval
            while not self._stopping and time.monotonic() < deadline:
                await asyncio.sleep(min(60.0, max(0.5, deadline - time.monotonic())))

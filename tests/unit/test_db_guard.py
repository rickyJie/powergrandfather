import sqlite3
from contextlib import closing

import pytest
from csm.config import settings
from csm.core.db_guard import make_auto_backup, preflight
from csm.core.single_instance import DbInstanceLock


@pytest.fixture
def database(tmp_path, monkeypatch):
    database = tmp_path / "custom.sqlite"
    monkeypatch.setattr(settings, "project_root", tmp_path)
    monkeypatch.setattr(settings, "db_path", database)
    return database


def test_restore_validates_backups_and_preserves_evidence(database):
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE report (text, payload)")
        db.execute("INSERT INTO report VALUES ('recover me', zeroblob(100000))")
        db.commit()
    backup = make_auto_backup()
    assert backup is not None
    assert backup.stat().st_mode & 0o777 == 0o600
    assert list(backup.parent.iterdir()) == [backup]
    (backup.parent / "csm-auto-99991231-000000.db").write_bytes(b"broken backup")
    database.write_bytes(b"broken live database")
    wal = database.with_name(database.name + "-wal")
    wal.write_bytes(b"old wal")
    assert preflight() == 0
    evidence, = database.parent.glob("custom.sqlite.corrupt-*[0-9]")
    assert evidence.read_bytes() == b"broken live database"
    assert evidence.with_name(evidence.name + "-wal").read_bytes() == b"old wal"
    assert not wal.exists()
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT text, length(payload) FROM report").fetchone() == ("recover me", 100000)


def test_recovery_refuses_a_database_owned_by_a_live_backend(database):
    database.write_bytes(b"broken live database")
    lock = DbInstanceLock(database)
    lock.acquire(timeout=0)
    try:
        assert preflight() == 1
        assert database.read_bytes() == b"broken live database"
        assert not list(database.parent.glob("custom.sqlite.corrupt-*"))
    finally:
        lock.release()


def test_failed_recovery_leaves_the_live_path_in_place(database):
    database.write_bytes(b"broken live database")
    backups = database.parent / "backups"
    backups.mkdir()
    (backups / "csm-auto-20991231-000000.db").write_bytes(b"broken backup")
    assert preflight() == 1
    assert database.read_bytes() == b"broken live database"
    assert not list(database.parent.glob(".csm-db-copy-*"))

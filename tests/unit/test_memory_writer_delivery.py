"""The delivery surface and the stamping surface must be the same set.

Every test here is a bug found in review on 2026-09-23. They share one
root cause: `_plan`'s predecessor decided what to WRITE from the live
entries alone, while the success path stamped `last_synced_hashes` for
everything in scope — so anything the plan quietly dropped was recorded
as delivered, and anything only present as a removal was never revisited.

Both failures are silent and permanent, which is why they get their own
file rather than a few more cases in `test_memory_writer.py`.
"""
from __future__ import annotations

import os
import tempfile

import pytest
from csm.models import Base
from csm.modules.memory.store import MemoryStore
from csm.modules.memory.writer import MemoryWriter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.unit.test_memory_writer import FakeAdapter, FakeRegistry


@pytest.fixture
async def db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    yield sm
    await engine.dispose()
    os.unlink(path)


async def _add(db, key, *, project_cwd, scope=("claude",), archived=False):
    async with db() as s:
        store = MemoryStore(s)
        row = await store.create(
            title=key, summary="hook", body="body",
            project_cwd=project_cwd, share_scope=list(scope), key=key,
        )
        if archived:
            await store.archive(row)
        await s.commit()


async def _hashes(db, key) -> dict:
    async with db() as s:
        row = await MemoryStore(s).get_by_key(key)
        return dict(row.last_synced_hashes or {})


async def _archive(db, key):
    async with db() as s:
        store = MemoryStore(s)
        await store.archive(await store.get_by_key(key))
        await s.commit()


# ---- C1: never report delivery of something never written -----------


async def test_a_global_entry_is_not_reported_synced_by_a_per_project_agent(db):
    """claude has no global store, so this entry cannot reach it at all.

    It used to be stamped with the real content hash anyway: the Memory
    panel showed `claude · synced` for a fact that existed only in CSM.
    """
    await _add(db, "global-fact", project_cwd=None)
    await _add(db, "repo-fact", project_cwd="/repo/a")
    claude = FakeAdapter("claude", global_store=False)
    res = await MemoryWriter(db, FakeRegistry([claude])).push_all(["claude"])

    assert claude.calls == [("/repo/a", ["repo-fact"])]
    assert (await _hashes(db, "repo-fact"))["claude"] != ""
    assert (await _hashes(db, "global-fact"))["claude"].startswith("UNSUPPORTED")
    assert res[0]["entries"] == 1 and res[0]["skipped"] == 1


async def test_an_unreachable_project_is_not_reported_synced(db):
    """Same claim for a project the adapter exposes no store for."""
    await _add(db, "a", project_cwd="/repo/known")
    await _add(db, "b", project_cwd="/repo/unknown")
    claude = FakeAdapter("claude", global_store=False)
    claude.known_projects = {"/repo/known"}
    await MemoryWriter(db, FakeRegistry([claude])).push_all(["claude"])

    assert [c[0] for c in claude.calls] == ["/repo/known"]
    assert (await _hashes(db, "b"))["claude"].startswith("UNSUPPORTED")


async def test_an_undeliverable_entry_does_not_churn_every_tick(db):
    """Settled means settled — otherwise one global fact makes every tick
    rewrite every project's store forever."""
    await _add(db, "global-fact", project_cwd=None)
    claude = FakeAdapter("claude", global_store=False)
    writer = MemoryWriter(db, FakeRegistry([claude]))
    await writer.push_all(["claude"])
    claude.calls.clear()
    res = await writer.push_all(["claude"])
    assert claude.calls == []
    assert res[0]["detail"] == "no changes"


async def test_giving_it_a_project_reopens_delivery(db):
    """The sentinel is bound to content, so a scope change un-settles it."""
    await _add(db, "fact", project_cwd=None)
    claude = FakeAdapter("claude", global_store=False)
    writer = MemoryWriter(db, FakeRegistry([claude]))
    await writer.push_all(["claude"])

    async with db() as s:
        store = MemoryStore(s)
        await store.update(await store.get_by_key("fact"), project_cwd="/repo/a")
        await s.commit()

    await writer.push_all(["claude"])
    assert claude.calls[-1] == ("/repo/a", ["fact"])
    assert not (await _hashes(db, "fact"))["claude"].startswith("UNSUPPORTED")


# ---- C2: a project that has only removals still gets swept -----------


async def test_archiving_the_last_entry_of_a_project_still_prunes_it(db):
    """Pruning happens while rewriting a project's store, so a project with
    nothing live left was never revisited — the file stayed on disk and
    `forget_agent` erased the only record that it was there."""
    await _add(db, "only", project_cwd="/repo/solo")
    claude = FakeAdapter("claude", global_store=False)
    writer = MemoryWriter(db, FakeRegistry([claude]))
    await writer.push_all(["claude"])
    claude.calls.clear()

    await _archive(db, "only")
    res = await writer.push_all(["claude"])

    # An empty entry list is the instruction to prune that project clean.
    assert claude.calls == [("/repo/solo", [])]
    assert res[0]["removed"] == 1
    assert "claude" not in await _hashes(db, "only")


async def test_removing_an_agent_from_scope_sweeps_its_last_project(db):
    await _add(db, "only", project_cwd="/repo/solo", scope=("claude",))
    claude = FakeAdapter("claude", global_store=False)
    writer = MemoryWriter(db, FakeRegistry([claude]))
    await writer.push_all(["claude"])
    claude.calls.clear()

    async with db() as s:
        store = MemoryStore(s)
        await store.update(await store.get_by_key("only"), share_scope=[])
        await s.commit()

    await writer.push_all(["claude"])
    assert claude.calls == [("/repo/solo", [])]


# ---- C3: an empty plan is a plan, not an error -----------------------


async def test_no_live_entries_does_not_mark_the_agent_unsupported(db):
    """Archiving everything used to stamp UNSUPPORTED across the corpus for
    a perfectly capable adapter, and since that value never equals a
    content hash, every later tick did it again."""
    await _add(db, "a", project_cwd="/repo/a")
    claude = FakeAdapter("claude", global_store=False)
    writer = MemoryWriter(db, FakeRegistry([claude]))
    await writer.push_all(["claude"])
    await _archive(db, "a")

    res = await writer.push_all(["claude"])
    assert res[0]["status"] == "ok"
    assert "claude" not in await _hashes(db, "a")

    claude.calls.clear()
    second = await writer.push_all(["claude"])
    assert claude.calls == [] and second[0]["detail"] == "no changes"


# ---- failure isolation ----------------------------------------------


async def test_a_failure_only_marks_what_was_being_pushed(db):
    """A settled entry must not be dragged into UNKNOWN by an unrelated
    write failure — that would force a full rewrite on the next tick."""
    await _add(db, "global-fact", project_cwd=None)
    await _add(db, "repo-fact", project_cwd="/repo/a")
    claude = FakeAdapter("claude", global_store=False)
    writer = MemoryWriter(db, FakeRegistry([claude]))
    await writer.push_all(["claude"])          # settles global-fact

    claude._boom = OSError("disk")
    async with db() as s:
        store = MemoryStore(s)
        await store.update(await store.get_by_key("repo-fact"), body="changed")
        await s.commit()
    res = await writer.push_all(["claude"])

    assert res[0]["status"] == "error"
    assert (await _hashes(db, "repo-fact"))["claude"] == "UNKNOWN"
    assert (await _hashes(db, "global-fact"))["claude"].startswith("UNSUPPORTED")

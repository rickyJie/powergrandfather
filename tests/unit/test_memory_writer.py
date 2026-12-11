"""MemoryWriter fanout — grouping, sentinels, idle-tick silence."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from csm.backends.base import Capability
from csm.models import Base
from csm.modules.memory.store import MemoryStore
from csm.modules.memory.writer import MemoryWriter
from csm.modules.sync.sentinels import HASH_SENTINEL_UNSUPPORTED
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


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


class FakeAdapter:
    """Records calls. `global_store` picks which store shape it claims."""

    def __init__(self, name, *, global_store: bool, caps=None, boom=None):
        self.name = name
        self._global = global_store
        self.capabilities = frozenset(
            caps if caps is not None else {Capability.MEMORY_STORE},
        )
        self.calls: list[tuple[str | None, list[str]]] = []
        self._boom = boom
        # Which projects this per-project adapter has a store for.
        self.known_projects: set[str] | None = None

    def memory_store_root(self, project_cwd):
        if self._global:
            return Path("/fake/global")
        if project_cwd is None:
            return None
        if self.known_projects is not None and project_cwd not in self.known_projects:
            return None
        return Path("/fake") / project_cwd.strip("/").replace("/", "-")

    def write_memory_store(self, entries, *, project_cwd):
        if self._boom:
            raise self._boom
        self.calls.append((project_cwd, [e.key for e in entries]))
        return {"written": [f"{e.key}.md" for e in entries], "pruned": []}

    def read_memory_store(self, project_cwd):
        return []


class FakeRegistry:
    def __init__(self, adapters):
        self._a = {a.name: a for a in adapters}

    def __contains__(self, name):
        return name in self._a

    def get(self, name):
        return self._a[name]

    def names(self):
        return list(self._a)


async def seed(db, specs):
    async with db() as s:
        store = MemoryStore(s)
        for key, cwd, scope in specs:
            await store.create(
                title=key, summary="h", body="b", project_cwd=cwd,
                share_scope=scope, key=key,
            )
        await s.commit()


async def test_global_store_gets_one_call_with_everything(db):
    """codex-shaped: one registry, projects are headings inside it."""
    await seed(db, [("a", "/r1", ["codex"]), ("b", "/r2", ["codex"])])
    ad = FakeAdapter("codex", global_store=True)
    res = await MemoryWriter(db, FakeRegistry([ad])).push_all(["codex"])

    assert len(ad.calls) == 1
    project, keys = ad.calls[0]
    assert project is None
    assert sorted(keys) == ["a", "b"]
    assert res[0]["status"] == "ok"


async def test_per_project_store_gets_one_call_per_project(db):
    """claude-shaped: a separate directory per project."""
    await seed(db, [("a", "/r1", ["claude"]), ("b", "/r1", ["claude"]),
                    ("c", "/r2", ["claude"])])
    ad = FakeAdapter("claude", global_store=False)
    await MemoryWriter(db, FakeRegistry([ad])).push_all(["claude"])

    calls = {p: sorted(k) for p, k in ad.calls}
    assert calls == {"/r1": ["a", "b"], "/r2": ["c"]}


async def test_whole_set_pushed_not_just_the_changed_entry(db):
    """The store is a block; pushing one entry would erase the others."""
    await seed(db, [("a", "/r1", ["codex"]), ("b", "/r1", ["codex"])])
    ad = FakeAdapter("codex", global_store=True)
    writer = MemoryWriter(db, FakeRegistry([ad]))
    await writer.push_all(["codex"])

    async with db() as s:
        store = MemoryStore(s)
        row = await store.get_by_key("a")
        await store.update(row, body="changed")
        await s.commit()

    await writer.push_all(["codex"])
    assert sorted(ad.calls[-1][1]) == ["a", "b"]


async def test_idle_tick_issues_no_adapter_calls(db):
    """A no-diff tick must not touch disk — 60s of churn for nothing."""
    await seed(db, [("a", "/r1", ["codex"])])
    ad = FakeAdapter("codex", global_store=True)
    writer = MemoryWriter(db, FakeRegistry([ad]))
    await writer.push_all(["codex"])
    assert len(ad.calls) == 1

    res = await writer.push_all(["codex"])
    assert len(ad.calls) == 1
    assert res[0]["detail"] == "no changes"


async def test_global_only_entries_skipped_for_per_project_adapter(db):
    """claude has nowhere to put a project-less fact; it stays unstamped."""
    await seed(db, [("g", None, ["claude"]), ("p", "/r1", ["claude"])])
    ad = FakeAdapter("claude", global_store=False)
    await MemoryWriter(db, FakeRegistry([ad])).push_all(["claude"])

    assert [p for p, _ in ad.calls] == ["/r1"]
    assert ad.calls[0][1] == ["p"]


async def test_unknown_project_is_not_invented(db):
    """A project claude has never opened gets no directory fabricated."""
    await seed(db, [("a", "/known", ["claude"]), ("b", "/unknown", ["claude"])])
    ad = FakeAdapter("claude", global_store=False)
    ad.known_projects = {"/known"}
    await MemoryWriter(db, FakeRegistry([ad])).push_all(["claude"])
    assert [p for p, _ in ad.calls] == ["/known"]


async def test_missing_capability_stamps_unsupported(db):
    """Sentinel, not retry-forever: the next tick must not try again."""
    await seed(db, [("a", "/r1", ["aider"])])
    ad = FakeAdapter("aider", global_store=True, caps=set())
    res = await MemoryWriter(db, FakeRegistry([ad])).push_all(["aider"])

    assert res[0]["status"] == "unsupported"
    async with db() as s:
        row = await MemoryStore(s).get_by_key("a")
        assert row.last_synced_hashes["aider"] == HASH_SENTINEL_UNSUPPORTED


async def test_adapter_error_is_isolated_and_marked_unknown(db):
    """UNKNOWN means retry-OK; one broken agent must not block the others."""
    await seed(db, [("a", "/r1", ["good", "bad"])])
    good = FakeAdapter("good", global_store=True)
    bad = FakeAdapter("bad", global_store=True, boom=OSError("disk gone"))
    res = await MemoryWriter(db, FakeRegistry([good, bad])).push_all(["bad", "good"])

    by_agent = {r["agent"]: r for r in res}
    assert by_agent["bad"]["status"] == "error"
    assert by_agent["good"]["status"] == "ok"
    assert len(good.calls) == 1

    async with db() as s:
        row = await MemoryStore(s).get_by_key("a")
        assert row.last_synced_hashes["bad"] == "UNKNOWN"
        assert row.last_synced_hashes["good"] not in ("UNKNOWN", HASH_SENTINEL_UNSUPPORTED)


async def test_archived_entry_is_dropped_and_forgotten(db):
    await seed(db, [("a", "/r1", ["codex"]), ("b", "/r1", ["codex"])])
    ad = FakeAdapter("codex", global_store=True)
    writer = MemoryWriter(db, FakeRegistry([ad]))
    await writer.push_all(["codex"])

    async with db() as s:
        store = MemoryStore(s)
        await store.archive(await store.get_by_key("b"))
        await s.commit()

    await writer.push_all(["codex"])
    assert ad.calls[-1][1] == ["a"]
    async with db() as s:
        row = await MemoryStore(s).get_by_key("b")
        assert "codex" not in (row.last_synced_hashes or {})


async def test_unregistered_agent_reports_unsupported(db):
    await seed(db, [("a", "/r1", ["ghost"])])
    res = await MemoryWriter(db, FakeRegistry([])).push_all(["ghost"])
    assert res[0]["status"] == "unsupported"

"""Memory REST surface + ingest two-step."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from csm.api.memory import router as memory_router
from csm.backends.base import Capability
from csm.models import Base
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


class FakeAdapter:
    name = "claude"
    capabilities = frozenset({Capability.MEMORY_STORE})

    def __init__(self, own=None):
        self._own = own or []
        self.written: list[tuple] = []

    def memory_store_root(self, project_cwd):
        return None if project_cwd is None else Path("/fake") / "p"

    def write_memory_store(self, entries, *, project_cwd):
        self.written.append((project_cwd, [e.key for e in entries]))
        return {"written": [], "pruned": []}

    def read_memory_store(self, project_cwd):
        return list(self._own)


class FakeRegistry:
    def __init__(self, adapters):
        self._a = {a.name: a for a in adapters}

    def __contains__(self, n):
        return n in self._a

    def get(self, n):
        return self._a[n]

    def names(self):
        return list(self._a)


@pytest.fixture
async def client():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    app.include_router(memory_router)
    app.state.sessionmaker = sm
    adapter = FakeAdapter(
        own=[
            {
                "title": "Their fact", "summary": "their hook", "kind": "feedback",
                "body": "the body", "origin_ref": "theirs.md", "project_cwd": "/data/p",
            },
        ],
    )
    app.state.adapter_registry = FakeRegistry([adapter])
    app.state.memory_writer = None
    app.state.adapter = adapter

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield c, app
    await engine.dispose()
    os.unlink(path)


def _payload(**over):
    base = {
        "title": "Main sync 收尾", "summary": "同步完要切回 llj_dev",
        "body": "完成后执行 git checkout llj_dev。", "kind": "feedback",
        "project_cwd": "/data/p", "share_scope": ["claude"],
    }
    return {**base, **over}


async def test_create_list_patch_archive(client):
    c, _ = client
    r = await c.post("/api/memory", json=_payload())
    assert r.status_code == 201
    row = r.json()
    assert row["key"] == "main-sync"
    assert row["sync_state"] == {}

    r = await c.get("/api/memory")
    assert [i["key"] for i in r.json()["items"]] == ["main-sync"]

    r = await c.patch(f"/api/memory/{row['id']}", json={"summary": "改过的钩子"})
    assert r.json()["summary"] == "改过的钩子"

    r = await c.delete(f"/api/memory/{row['id']}")
    assert r.status_code == 200
    # Archived rows are hidden by default but still exist — the row is
    # what records which agents still hold a copy.
    assert (await c.get("/api/memory")).json()["items"] == []
    assert len((await c.get("/api/memory?include_archived=true")).json()["items"]) == 1


async def test_bad_kind_is_422(client):
    c, _ = client
    r = await c.post("/api/memory", json=_payload(kind="nonsense"))
    assert r.status_code == 422


async def test_all_chinese_title_gets_a_fallback_key(client):
    """This user writes titles in Chinese; 422-ing them is not an option.

    The slug is an identifier, not a label — an opaque stable key is a
    far better answer than refusing to store the memory.
    """
    c, _ = client
    r = await c.post("/api/memory", json=_payload(title="同步完要切回开发分支"))
    assert r.status_code == 201
    key = r.json()["key"]
    assert key.startswith("mem-")

    from csm.modules.memory.store import KEY_RE
    assert KEY_RE.match(key)

    # Stable: the same title yields the same base, and the collision
    # suffix keeps two same-titled facts distinct.
    r2 = await c.post("/api/memory", json=_payload(title="同步完要切回开发分支"))
    assert r2.json()["key"] == f"{key}-2"


async def test_list_filters(client):
    c, _ = client
    await c.post("/api/memory", json=_payload(title="A", project_cwd="/p1"))
    await c.post("/api/memory", json=_payload(title="B", project_cwd="/p2", kind="project"))
    assert len((await c.get("/api/memory?project_cwd=/p1")).json()["items"]) == 1
    assert len((await c.get("/api/memory?kind=project")).json()["items"]) == 1


async def test_sync_state_is_derived_not_raw_hash(client):
    """A hex digest means nothing to a UI; the comparison happens here."""
    from csm.modules.memory.store import MemoryStore

    c, app = client
    r = await c.post("/api/memory", json=_payload())
    entry_id = r.json()["id"]

    async with app.state.sessionmaker() as s:
        store = MemoryStore(s)
        row = await store.get(entry_id)
        MemoryStore.mark_synced(row, "claude")
        MemoryStore.mark_synced(row, "codex", "UNSUPPORTED")
        await s.commit()

    got = (await c.get("/api/memory")).json()["items"][0]
    assert got["sync_state"] == {"claude": "synced", "codex": "UNSUPPORTED"}

    # Editing the body makes the previously-synced agent stale again.
    await c.patch(f"/api/memory/{entry_id}", json={"body": "新的正文"})
    got = (await c.get("/api/memory")).json()["items"][0]
    assert got["sync_state"]["claude"] != "synced"


async def test_patch_missing_is_404(client):
    c, _ = client
    assert (await c.patch("/api/memory/999", json={"title": "x"})).status_code == 404
    assert (await c.delete("/api/memory/999")).status_code == 404


async def test_sync_without_writer_is_503(client):
    c, _ = client
    assert (await c.post("/api/memory/sync")).status_code == 503


# ---- ingest two-step ------------------------------------------------

async def test_ingest_returns_candidates_without_writing(client):
    c, _ = client
    r = await c.post("/api/memory/ingest?agent=claude&project_cwd=/data/p")
    cands = r.json()["candidates"]
    assert [x["title"] for x in cands] == ["Their fact"]
    assert cands[0]["proposed_key"] == "their-fact"
    assert cands[0]["already_imported"] is False
    # Nothing landed.
    assert (await c.get("/api/memory")).json()["items"] == []


async def test_ingest_confirm_imports_selected_only(client):
    c, _ = client
    r = await c.post(
        "/api/memory/ingest/confirm",
        json={
            "agent": "claude", "project_cwd": "/data/p",
            "origin_refs": ["theirs.md"], "share_scope": ["codex"],
        },
    )
    created = r.json()["created"]
    assert len(created) == 1
    assert created[0]["origin"] == "claude"
    assert created[0]["origin_ref"] == "theirs.md"
    assert created[0]["share_scope"] == ["codex"]

    # Re-running reports it as already imported rather than duplicating.
    cands = (
        await c.post("/api/memory/ingest?agent=claude&project_cwd=/data/p")
    ).json()["candidates"]
    assert cands[0]["already_imported"] is True
    assert cands[0]["existing_key"] == "their-fact"

    again = await c.post(
        "/api/memory/ingest/confirm",
        json={"agent": "claude", "project_cwd": "/data/p", "origin_refs": ["theirs.md"]},
    )
    assert again.json()["created"] == []
    assert len((await c.get("/api/memory")).json()["items"]) == 1


async def test_ingest_confirm_ignores_unticked_refs(client):
    c, _ = client
    r = await c.post(
        "/api/memory/ingest/confirm",
        json={"agent": "claude", "project_cwd": "/data/p", "origin_refs": ["other.md"]},
    )
    assert r.json()["created"] == []


async def test_ingest_unknown_agent_is_404(client):
    c, _ = client
    r = await c.post("/api/memory/ingest?agent=ghost&project_cwd=/data/p")
    assert r.status_code == 404


# ---- scheduled-delivery state ---------------------------------------
#
# The panel has a `Sync now` button and per-agent `pending` chips. Without
# knowing the cadence it cannot tell "will clear on the next tick" from
# "will never clear because Auto-sync is off" — and since delivery moved
# onto the shared sync cadence (2026-09-23) that wait is hours, not a
# minute, so guessing wrong is a support question.


async def _set_config(app, **cols):
    from csm.models.sync_common import SyncModule
    from csm.models.sync_config import SyncConfig

    async with app.state.sessionmaker() as s:
        s.add(SyncConfig(module=SyncModule.MEMORY_STORE.value,
                         enrolled_agents=[], **cols))
        await s.commit()


async def test_auto_state_absent_config_reads_as_enabled(client):
    c, _ = client
    auto = (await c.get("/api/memory")).json()["auto"]
    # Same default the scheduler applies to a pre-migration DB.
    assert auto["enabled"] is True
    assert auto["scheduled"] is False  # no module has an interval yet


async def test_auto_state_reports_the_shared_cadence(client):
    c, app = client
    await _set_config(app, enabled=True, tick_interval_hours=24)
    auto = (await c.get("/api/memory")).json()["auto"]
    assert auto == {"enabled": True, "interval_minutes": 1440, "scheduled": True}


async def test_auto_state_off_when_interval_is_zero(client):
    """Auto-sync OFF writes 0 to every module rather than disabling them."""
    c, app = client
    await _set_config(app, enabled=True, tick_interval_hours=0,
                      tick_interval_minutes=0)
    auto = (await c.get("/api/memory")).json()["auto"]
    assert auto["enabled"] is True and auto["scheduled"] is False


async def test_auto_state_off_when_module_disabled(client):
    c, app = client
    await _set_config(app, enabled=False, tick_interval_hours=24)
    auto = (await c.get("/api/memory")).json()["auto"]
    assert auto["enabled"] is False and auto["scheduled"] is False

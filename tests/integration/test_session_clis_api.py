"""Integration tests for `/api/session-clis`.

The endpoint merges three sources — the shipped catalogue, the user's DB rows,
and a narrow machine scan — and the contract worth pinning is that the DB is
only ever an OVERLAY. Mirroring the catalogue into the table at any point would
create a second source of truth that goes stale the moment the YAML is edited,
which is precisely the divergence this design exists to prevent.
"""
from __future__ import annotations

import pytest
from csm.api.session_clis import router
from csm.backends.catalogue import load_catalogue
from csm.models import Base, SessionCli
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
async def app_and_sm(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'t.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)

    app = FastAPI()
    app.include_router(router)
    app.state.sessionmaker = sm
    yield app, sm
    await engine.dispose()


@pytest.fixture
async def client(app_and_sm):
    app, _sm = app_and_sm
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as ac:
        yield ac


async def test_lists_every_catalogue_entry_including_uninstalled(client):
    """Uninstalled entries stay visible on purpose.

    Detection can only report what is here; a curated list is the only thing
    that can tell you what exists to go and get. Filtering these out would make
    the page answer a strictly worse question.
    """
    r = await client.get("/api/session-clis")
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert {i["id"] for i in items} >= {s.id for s in load_catalogue()}
    assert any(not i["installed"] for i in items), "expected some uninstalled rows"


async def test_external_entries_advertise_only_recommended_profile_features(client):
    """ACP capabilities belong to a selected profile, not the PTY adapter."""
    items = (await client.get("/api/session-clis")).json()["items"]
    for item in items:
        if item["kind"] == "external":
            recommended = next((profile for profile in item["runtime_profiles"]
                                if profile["recommended"]), None)
            assert item["capabilities"] == sorted(
                recommended["features"] if recommended else []
            )
    for name in ("opencode", "cursor-agent"):
        item = next(item for item in items if item["id"] == name)
        assert set(item["capabilities"]) == {"raw_terminal", "resume"}
        recommended = next(profile for profile in item["runtime_profiles"]
                           if profile["recommended"])
        assert recommended["id"] == "terminal-v1"
        acp = next(profile for profile in item["runtime_profiles"]
                   if profile["id"] == "acp-v1")
        assert {"structured_messages", "history", "resume"} <= set(acp["features"])
        assert acp["recommended"] is False


async def test_everything_is_enabled_until_the_user_says_otherwise(client):
    items = (await client.get("/api/session-clis")).json()["items"]
    assert all(i["enabled"] for i in items)


async def test_listing_does_not_write_override_rows(client, app_and_sm):
    """Absence of a row means "catalogue default" — reading must not change that.

    If GET seeded rows, the table would become a stale mirror of the YAML and
    later catalogue edits would be silently ignored for every seeded id.
    """
    _app, sm = app_and_sm
    await client.get("/api/session-clis")
    async with sm() as db:
        assert (await db.execute(select(SessionCli))).scalars().all() == []


async def test_toggle_creates_exactly_one_override_row(client, app_and_sm):
    _app, sm = app_and_sm
    target = load_catalogue()[0].id
    r = await client.patch(f"/api/session-clis/{target}", json={"enabled": False})
    assert r.status_code == 200, r.text

    async with sm() as db:
        rows = (await db.execute(select(SessionCli))).scalars().all()
    assert len(rows) == 1
    assert rows[0].id == target
    assert rows[0].enabled is False
    assert rows[0].user_defined is False

    items = (await client.get("/api/session-clis")).json()["items"]
    assert next(i for i in items if i["id"] == target)["enabled"] is False


async def test_toggle_rejects_an_unknown_id(client):
    r = await client.patch("/api/session-clis/not-a-real-cli", json={"enabled": False})
    assert r.status_code == 404


async def test_custom_entry_requires_the_binary_to_exist_now(client):
    """"It was there when I added it" beats a PTY that dies on spawn."""
    r = await client.post(
        "/api/session-clis",
        json={"id": "ghost", "bin": "definitely-not-a-real-binary-xyz"},
    )
    assert r.status_code == 400
    assert "not found on PATH" in r.json()["detail"]


async def test_custom_entry_round_trips(client):
    r = await client.post(
        "/api/session-clis",
        json={"id": "my-sh", "label": "My Shell", "bin": "sh"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["user_defined"] is True
    assert r.json()["installed"] is True

    items = (await client.get("/api/session-clis")).json()["items"]
    mine = next(i for i in items if i["id"] == "my-sh")
    assert mine["label"] == "My Shell"
    assert mine["user_defined"] is True


async def test_custom_entry_cannot_shadow_a_catalogue_id(client):
    """Two rows claiming one id is the ambiguity the overlay model avoids."""
    taken = load_catalogue()[0].id
    r = await client.post("/api/session-clis", json={"id": taken, "bin": "sh"})
    assert r.status_code == 409


async def test_delete_removes_a_custom_entry(client):
    await client.post("/api/session-clis", json={"id": "my-sh", "bin": "sh"})
    r = await client.delete("/api/session-clis/my-sh")
    assert r.status_code == 200
    items = (await client.get("/api/session-clis")).json()["items"]
    assert not any(i["id"] == "my-sh" for i in items)


async def test_delete_of_an_override_restores_the_catalogue_default(client):
    target = load_catalogue()[0].id
    await client.patch(f"/api/session-clis/{target}", json={"enabled": False})
    await client.delete(f"/api/session-clis/{target}")
    items = (await client.get("/api/session-clis")).json()["items"]
    assert next(i for i in items if i["id"] == target)["enabled"] is True


async def test_discover_never_returns_catalogued_names(client):
    r = await client.get("/api/session-clis/discover")
    assert r.status_code == 200
    known = {b for s in load_catalogue() for b in s.bins}
    assert set(r.json()["candidates"]).isdisjoint(known)

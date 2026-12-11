"""ACP session lifecycle and HTTP contract with a deterministic local agent."""
from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from csm.api.sessions import acp_conversation_stream
from csm.api.sessions import router as sessions_router
from csm.backends import build_default_registry
from csm.backends.catalogue import CliSpec
from csm.core.event_stream import EventStream
from csm.models import Base, Session
from csm.models.session import SessionStatus
from csm.modules.session_manager.manager import SessionManager
from csm.runtime.contracts import ControlKind, EventKind, RuntimeProfile, SessionFeature
from fastapi import FastAPI, WebSocketDisconnect
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

FAKE_AGENT = Path(__file__).parents[1] / "fixtures" / "fake_acp_agent.py"


@pytest.fixture
async def acp_client(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'acp.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    registry = build_default_registry()
    events = EventStream(projects_root=tmp_path, poll_interval_sec=10)
    manager = SessionManager(sm, events, registry)
    profile = RuntimeProfile(
        id="acp-v1", label="ACP", control=ControlKind.ACP,
        events=EventKind.ACP, command=(sys.executable, str(FAKE_AGENT)),
        features=frozenset({SessionFeature.STRUCTURED_MESSAGES, SessionFeature.HISTORY,
                            SessionFeature.RESUME, SessionFeature.PERMISSION_INTERACTIONS}),
        recommended=True,
    )
    spec = CliSpec(
        id="opencode", label="OpenCode", kind="external",
        bins=("opencode",), argv=("{bin}",), profiles=(profile,),
    )
    cursor = replace(
        spec, id="cursor-agent", label="Cursor Agent", bins=("cursor-agent",)
    )
    monkeypatch.setattr("csm.backends.catalogue.load_catalogue", lambda: (spec, cursor))
    monkeypatch.setattr("csm.backends.catalogue.resolve_binary", lambda _spec: sys.executable)
    app = FastAPI()
    app.state.sessionmaker = sm
    app.state.session_manager = manager
    app.state.conversation_store = manager.conversation_store
    app.state.adapter_registry = registry
    app.include_router(sessions_router)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, tmp_path, sm, app
    finally:
        await manager.shutdown()
        await events.stop()
        await engine.dispose()


async def _wait_pending(client: AsyncClient, sid: str) -> dict:
    for _ in range(100):
        response = await client.get(f"/api/sessions/{sid}/conversation/snapshot")
        assert response.status_code == 200, response.text
        pending = response.json()["pending_interactions"]
        if pending:
            return pending[0]
        await asyncio.sleep(0.02)
    raise AssertionError("fake ACP permission request did not arrive")


async def test_acp_create_prompt_history_stop_and_resume(acp_client):
    client, project, _sm, _app = acp_client
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    })
    assert created.status_code == 200, created.text
    first = created.json()
    assert first["status"] == "idle"
    assert first["runtime"]["control"] == "acp"
    assert first["runtime"]["profile_id"] == "acp-v1"
    assert first["external_session_id"] == "fake-session"
    sid = first["id"]

    sent = await client.post(f"/api/sessions/{sid}/message", json={
        "text": "hello", "client_msg_id": "client-one",
    })
    assert sent.status_code == 200, sent.text
    receipt = sent.json()
    assert receipt["accepted"] and not receipt["deduplicated"]
    duplicate = await client.post(f"/api/sessions/{sid}/message", json={
        "text": "hello", "client_msg_id": "client-one",
    })
    assert duplicate.json()["deduplicated"]
    assert duplicate.json()["command_id"] == receipt["command_id"]
    conflict = await client.post(f"/api/sessions/{sid}/message", json={
        "text": "different", "client_msg_id": "client-one",
    })
    assert conflict.status_code == 409

    interaction = await _wait_pending(client, sid)
    answered = await client.post(
        f"/api/sessions/{sid}/conversation/interactions/{interaction['id']}/answer",
        json={"revision": interaction["revision"], "response": {
            "outcome": {"outcome": "selected", "optionId": "allow-once"},
        }},
    )
    assert answered.status_code == 200, answered.text
    observed = False
    for _ in range(100):
        changes = (await client.get(
            f"/api/sessions/{sid}/conversation/changes", params={"after": 0}
        )).json()["changes"]
        observed = any(change["type"] == "command.update" and
                       change["payload"].get("state") == "observed" for change in changes)
        if observed:
            break
        await asyncio.sleep(0.02)
    assert observed
    snapshot = (await client.get(f"/api/sessions/{sid}/conversation/snapshot")).json()
    assert snapshot["stream_seq"] >= 1
    assert any(item["role"] == "user" for item in snapshot["items"])
    assert any(item["role"] == "assistant" for item in snapshot["items"])
    assert snapshot["pending_interactions"] == []
    preview = None
    for _ in range(100):
        detail = (await client.get(f"/api/sessions/{sid}")).json()
        preview = detail.get("last_assistant_msg")
        if preview:
            break
        await asyncio.sleep(0.02)
    assert preview == "hello world"

    stopped = await client.delete(f"/api/sessions/{sid}")
    assert stopped.status_code == 200, stopped.text
    resumed = await client.post(f"/api/sessions/{sid}/resume")
    assert resumed.status_code == 200, resumed.text
    second = resumed.json()
    assert second["runtime"]["conversation_id"] == first["runtime"]["conversation_id"]
    assert second["runtime"]["runtime_epoch"] == 2
    assert second["external_session_id"] == "fake-session"
    history = (await client.get(
        f"/api/sessions/{second['id']}/conversation/snapshot"
    )).json()
    assert len(history["items"]) >= len(snapshot["items"])


async def test_acp_rejects_argv_override(acp_client):
    client, project, _sm, _app = acp_client
    response = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode", "argv": ["/bin/sh"],
    })
    assert response.status_code == 400


async def test_acp_accepts_legacy_catalogue_default_argv(acp_client, monkeypatch):
    client, project, _sm, _app = acp_client
    monkeypatch.delenv("CSM_ALLOW_ARBITRARY_ARGV", raising=False)
    response = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode", "argv": [sys.executable],
    })
    assert response.status_code == 200, response.text
    assert response.json()["runtime"]["control"] == "acp"


async def test_acp_startup_permission_can_be_answered_over_api(acp_client, monkeypatch):
    client, project, sm, _app = acp_client
    monkeypatch.setenv("FAKE_ACP_STARTUP_PERMISSION", "1")
    opening = asyncio.create_task(client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    }))
    sid = None
    for _ in range(100):
        async with sm() as db:
            sid = await db.scalar(select(Session.id).where(
                Session.agent == "opencode", Session.status == SessionStatus.STARTING
            ))
        if sid:
            break
        await asyncio.sleep(0.02)
    assert sid is not None
    interaction = await _wait_pending(client, sid)
    answered = await client.post(
        f"/api/sessions/{sid}/conversation/interactions/{interaction['id']}/answer",
        json={"revision": 1, "response": {
            "outcome": {"outcome": "selected", "optionId": "allow-once"},
        }},
    )
    assert answered.status_code == 200, answered.text
    created = await asyncio.wait_for(opening, 2)
    assert created.status_code == 200, created.text
    assert created.json()["id"] == sid


async def test_acp_async_create_returns_sid_before_startup_permission(
    acp_client, monkeypatch,
):
    client, project, _sm, _app = acp_client
    monkeypatch.setenv("FAKE_ACP_STARTUP_PERMISSION", "1")
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode", "start_async": True,
    })
    assert created.status_code == 202, created.text
    row = created.json()
    assert row["runtime"]["control"] == "acp"
    assert row["status"] in {"starting", "waiting_auth"}
    sid = row["id"]
    interaction = await _wait_pending(client, sid)
    answered = await client.post(
        f"/api/sessions/{sid}/conversation/interactions/{interaction['id']}/answer",
        json={"revision": interaction["revision"], "response": {
            "outcome": {"outcome": "selected", "optionId": "allow-once"},
        }},
    )
    assert answered.status_code == 200, answered.text
    for _ in range(100):
        detail = await client.get(f"/api/sessions/{sid}")
        if detail.json()["status"] == "idle":
            assert detail.json()["external_session_id"] == "fake-session"
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("asynchronous ACP startup did not complete")


async def test_acp_async_resume_returns_new_sid_before_load_permission(
    acp_client, monkeypatch,
):
    client, project, _sm, _app = acp_client
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    })
    old = created.json()
    assert (await client.delete(f"/api/sessions/{old['id']}")).status_code == 200
    monkeypatch.setenv("FAKE_ACP_LOAD_PERMISSION", "1")
    resumed = await client.post(
        f"/api/sessions/{old['id']}/resume", params={"start_async": "true"},
    )
    assert resumed.status_code == 202, resumed.text
    new = resumed.json()
    assert new["id"] != old["id"]
    assert new["runtime"]["conversation_id"] == old["runtime"]["conversation_id"]
    assert new["runtime"]["runtime_epoch"] == 2
    interaction = await _wait_pending(client, new["id"])
    competing = asyncio.create_task(client.post(
        f"/api/sessions/{old['id']}/resume", params={"start_async": "true"},
    ))
    await asyncio.sleep(0.05)
    assert not competing.done()
    answered = await client.post(
        f"/api/sessions/{new['id']}/conversation/interactions/{interaction['id']}/answer",
        json={"revision": interaction["revision"], "response": {
            "outcome": {"outcome": "selected", "optionId": "allow-once"},
        }},
    )
    assert answered.status_code == 200, answered.text
    for _ in range(100):
        detail = (await client.get(f"/api/sessions/{new['id']}")).json()
        predecessor = (await client.get(f"/api/sessions/{old['id']}")).json()
        if detail["status"] == "idle" and predecessor["superseded_by"] == new["id"]:
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("asynchronous ACP resume did not complete")
    repeated = await asyncio.wait_for(competing, 2)
    assert repeated.status_code == 409


async def test_acp_missing_resume_history_returns_410_on_retries(acp_client):
    client, project, sm, _app = acp_client
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    })
    sid = created.json()["id"]
    assert (await client.delete(f"/api/sessions/{sid}")).status_code == 200
    async with sm() as db:
        row = await db.get(Session, sid)
        row.external_session_id = "missing-native-history"
        await db.commit()
    for _ in range(2):
        resumed = await client.post(f"/api/sessions/{sid}/resume")
        assert resumed.status_code == 410, resumed.text
    async with sm() as db:
        old = await db.get(Session, sid)
        assert old.superseded_by is None


async def test_acp_startup_can_be_stopped_while_waiting_for_permission(
    acp_client, monkeypatch,
):
    client, project, sm, _app = acp_client
    monkeypatch.setenv("FAKE_ACP_STARTUP_PERMISSION", "1")
    opening = asyncio.create_task(client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    }))
    sid = None
    for _ in range(100):
        async with sm() as db:
            sid = await db.scalar(select(Session.id).where(
                Session.agent == "opencode", Session.status == SessionStatus.WAITING_AUTH
            ))
        if sid:
            break
        await asyncio.sleep(0.02)
    assert sid is not None
    stopped = await client.delete(f"/api/sessions/{sid}")
    assert stopped.status_code == 200, stopped.text
    response = await asyncio.wait_for(opening, 2)
    assert response.status_code == 502
    async with sm() as db:
        row = await db.get(Session, sid)
        assert row.status == SessionStatus.EXITED


async def test_acp_usage_snapshot_separates_turn_and_context(acp_client, monkeypatch):
    client, project, _sm, _app = acp_client
    monkeypatch.setenv("FAKE_ACP_TURN_USAGE", "1")
    monkeypatch.setenv("FAKE_ACP_LIVE_USAGE_UPDATE", "1")
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    })
    sid = created.json()["id"]
    sent = await client.post(f"/api/sessions/{sid}/message", json={
        "text": "usage", "client_msg_id": "usage-one",
    })
    assert sent.status_code == 200, sent.text
    interaction = await _wait_pending(client, sid)
    answered = await client.post(
        f"/api/sessions/{sid}/conversation/interactions/{interaction['id']}/answer",
        json={"revision": 1, "response": {
            "outcome": {"outcome": "selected", "optionId": "allow-once"},
        }},
    )
    assert answered.status_code == 200
    snapshot = {}
    for _ in range(100):
        snapshot = (await client.get(
            f"/api/sessions/{sid}/conversation/snapshot"
        )).json()
        if any(turn["turn_usage"] for turn in snapshot["turns"]):
            break
        await asyncio.sleep(0.02)
    assert snapshot["session_usage"]["context_used"] == 20
    assert snapshot["session_usage"]["context_size"] == 200
    assert snapshot["turns"][0]["turn_usage"]["total_tokens"] == 15


async def test_acp_load_capability_controls_resume_feature(acp_client, monkeypatch):
    client, project, _sm, _app = acp_client
    monkeypatch.setenv("FAKE_ACP_LOAD_SESSION", "0")
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    })
    assert created.status_code == 200, created.text
    row = created.json()
    assert "resume" not in row["runtime"]["features"]
    assert (await client.delete(f"/api/sessions/{row['id']}")).status_code == 200
    resumed = await client.post(f"/api/sessions/{row['id']}/resume")
    assert resumed.status_code == 422


async def test_cursor_empty_load_rejection_is_explained(acp_client, monkeypatch):
    client, project, _sm, _app = acp_client
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "cursor-agent",
    })
    assert created.status_code == 200, created.text
    sid = created.json()["id"]
    assert (await client.delete(f"/api/sessions/{sid}")).status_code == 200
    monkeypatch.setenv("FAKE_ACP_LOAD_INVALID_PARAMS", "1")
    resumed = await client.post(f"/api/sessions/{sid}/resume")
    assert resumed.status_code == 410, resumed.text
    assert "empty session" in resumed.json()["detail"]


async def test_acp_stream_replays_changes_after_snapshot_cursor(acp_client):
    client, project, _sm, app = acp_client
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    })
    sid = created.json()["id"]
    snapshot = (await client.get(
        f"/api/sessions/{sid}/conversation/snapshot"
    )).json()
    sent = await client.post(f"/api/sessions/{sid}/message", json={
        "text": "stream", "client_msg_id": "stream-one",
    })
    assert sent.status_code == 200, sent.text

    class Socket:
        def __init__(self):
            self.app = app
            self.query_params = {"after": str(snapshot["stream_seq"])}
            self.cookies = {}
            self.headers = {}
            self.frames = []

        async def accept(self):
            pass

        async def send_json(self, value):
            self.frames.append(value)

        async def receive_text(self):
            raise WebSocketDisconnect()

        async def close(self, code):
            raise AssertionError(f"unexpected websocket close: {code}")

    socket = Socket()
    await acp_conversation_stream(sid, socket)
    changes = [change for frame in socket.frames for change in frame["changes"]]
    assert any(change["type"] == "command.created" and
               change["payload"]["client_msg_id"] == "stream-one" for change in changes)
    assert [change["stream_seq"] for change in changes] == sorted(
        change["stream_seq"] for change in changes
    )


async def test_acp_stream_answers_mobile_heartbeat_with_json_pong(acp_client):
    client, project, _sm, app = acp_client
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    })
    sid = created.json()["id"]

    class Socket:
        def __init__(self):
            self.app = app
            self.query_params = {"after": "0"}
            self.cookies = {}
            self.headers = {}
            self.frames = []
            self.received = False

        async def accept(self):
            pass

        async def send_json(self, value):
            self.frames.append(value)

        async def receive_text(self):
            if not self.received:
                self.received = True
                return "ping"
            raise WebSocketDisconnect()

        async def close(self, code):
            raise AssertionError(f"unexpected websocket close: {code}")

    socket = Socket()
    await acp_conversation_stream(sid, socket)
    assert {"type": "pong"} in socket.frames


async def test_acp_cancel_resolves_pending_permission(acp_client):
    client, project, _sm, _app = acp_client
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    })
    sid = created.json()["id"]
    assert (await client.post(f"/api/sessions/{sid}/message", json={
        "text": "cancel", "client_msg_id": "cancel-one",
    })).status_code == 200
    interaction = await _wait_pending(client, sid)
    cancelled = await client.post(f"/api/sessions/{sid}/conversation/cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["cancel_requested"] is True
    for _ in range(100):
        snapshot = (await client.get(
            f"/api/sessions/{sid}/conversation/snapshot"
        )).json()
        if snapshot["pending_interactions"] == [] and any(
            turn["state"] == "cancelled" for turn in snapshot["turns"]
        ):
            break
        await asyncio.sleep(0.02)
    assert snapshot["pending_interactions"] == []
    assert any(turn["state"] == "cancelled" for turn in snapshot["turns"])
    stale = await client.post(
        f"/api/sessions/{sid}/conversation/interactions/{interaction['id']}/answer",
        json={"revision": 1, "response": {
            "outcome": {"outcome": "selected", "optionId": "allow-once"},
        }},
    )
    assert stale.status_code == 409


async def test_acp_child_exit_finalizes_session(acp_client, monkeypatch):
    client, project, sm, _app = acp_client
    monkeypatch.setenv("FAKE_ACP_EXIT_AFTER_NEW", "1")
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    })
    assert created.status_code == 200, created.text
    sid = created.json()["id"]
    row = None
    for _ in range(100):
        async with sm() as db:
            row = await db.get(Session, sid)
        if row.status in {SessionStatus.EXITED, SessionStatus.CRASHED}:
            break
        await asyncio.sleep(0.02)
    assert row.status == SessionStatus.EXITED


async def test_acp_history_pages_do_not_overlap(acp_client):
    client, project, _sm, _app = acp_client
    created = await client.post("/api/sessions", json={
        "cwd": str(project), "agent": "opencode",
    })
    sid = created.json()["id"]
    for index in range(2):
        sent = await client.post(f"/api/sessions/{sid}/message", json={
            "text": f"page {index}", "client_msg_id": f"page-{index}",
        })
        assert sent.status_code == 200, sent.text
        interaction = await _wait_pending(client, sid)
        answered = await client.post(
            f"/api/sessions/{sid}/conversation/interactions/{interaction['id']}/answer",
            json={"revision": 1, "response": {
                "outcome": {"outcome": "selected", "optionId": "allow-once"},
            }},
        )
        assert answered.status_code == 200, answered.text
        for _ in range(100):
            snap = (await client.get(
                f"/api/sessions/{sid}/conversation/snapshot"
            )).json()
            if any(command["client_msg_id"] == f"page-{index}" and
                   command["state"] == "observed" for command in snap["recent_commands"]):
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("ACP command was not observed")

    all_items = (await client.get(
        f"/api/sessions/{sid}/conversation/snapshot", params={"limit": 100}
    )).json()["items"]
    seen = []
    before = None
    while True:
        params = {"limit": 2}
        if before is not None:
            params["before_ordinal"] = before
        page = (await client.get(
            f"/api/sessions/{sid}/conversation/snapshot", params=params
        )).json()
        seen.extend(item["id"] for item in page["items"])
        before = page["next_before_ordinal"]
        if before is None:
            break
    assert set(seen) == {item["id"] for item in all_items}
    assert len(seen) == len(set(seen))

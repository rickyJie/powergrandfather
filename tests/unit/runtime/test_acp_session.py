from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
from csm.runtime.acp_client import AcpProcessExited, AcpProtocolError, AcpRemoteError
from csm.runtime.acp_session import AcpSession, session_reopen_method

FIXTURE = Path(__file__).parents[2] / "fixtures" / "fake_acp_agent.py"


# ---- reopen-method selection ------------------------------------------------
#
# Two mechanisms reopen an ACP conversation and they are not interchangeable:
# `session/load` replays history as updates, `session/resume` restores state
# and replays nothing. The preference order is pinned here because a client
# that can replay gets its transcript for free.


@pytest.mark.parametrize(
    ("capabilities", "expected"),
    [
        # The ACP v1 standard.
        ({"loadSession": True}, "session/load"),
        # DeepSeek Harness: newer extension, no loadSession.
        ({"sessionCapabilities": {"resume": {}}}, "session/resume"),
        # Both advertised — replay wins.
        (
            {"loadSession": True, "sessionCapabilities": {"resume": {}}},
            "session/load",
        ),
        # Neither.
        ({}, None),
        # `resume` listed but as a sibling of sessionCapabilities, not inside it.
        ({"resume": {}}, None),
        # Malformed shapes must not crash the handshake for agents that DO
        # support load. Truthiness is not enough: only a literal True means the
        # agent promised to honour session/load.
        ({"loadSession": "yes"}, None),
        ({"loadSession": 1}, None),
        ({"sessionCapabilities": "resume"}, None),
        ({"sessionCapabilities": None}, None),
        ({"sessionCapabilities": {"list": {}}}, None),
    ],
)
def test_session_reopen_method_picks_the_available_mechanism(
    capabilities: dict, expected: str | None
) -> None:
    assert session_reopen_method(capabilities) == expected


async def test_load_preferred_when_agent_offers_both() -> None:
    """A resumed `load` session reports which method opened it."""
    command = (sys.executable, str(FIXTURE))
    created = await AcpSession.open(command, cwd=FIXTURE.parent, timeout=1)
    try:
        assert created.reopen_method is None, "a fresh session was not reopened"
        reopened = await AcpSession.open(
            command, cwd=FIXTURE.parent,
            external_session_id=created.session_id, timeout=1,
        )
        try:
            assert reopened.reopen_method == "session/load"
        finally:
            await reopened.close()
    finally:
        await created.close()


async def test_acp_session_creates_and_loads_the_same_external_conversation() -> None:
    command = (sys.executable, str(FIXTURE))
    first = await AcpSession.open(command, cwd=FIXTURE.parent, timeout=1)
    try:
        assert first.session_id == "fake-session"
        assert first.agent_capabilities["loadSession"] is True
        assert first.session_info["sessionId"] == first.session_id
        assert first.protocol_version == 1
    finally:
        await first.close()

    resumed = await AcpSession.open(
        command, cwd=FIXTURE.parent, external_session_id=first.session_id, timeout=1
    )
    try:
        assert resumed.session_id == first.session_id
        assert resumed.session_info == {}
    finally:
        await resumed.close()


async def test_acp_session_reports_missing_remote_session() -> None:
    with pytest.raises(AcpRemoteError, match="session not found"):
        await AcpSession.open(
            (sys.executable, str(FIXTURE)),
            cwd=FIXTURE.parent,
            external_session_id="gone",
            timeout=1,
        )


async def test_blank_resume_id_cannot_silently_create_a_new_session() -> None:
    with pytest.raises(ValueError, match="cannot be blank"):
        await AcpSession.open(
            (sys.executable, str(FIXTURE)),
            cwd=FIXTURE.parent,
            external_session_id="  ",
            timeout=1,
        )


async def test_new_session_delivers_updates_sent_before_its_response() -> None:
    updates: list[dict] = []

    async def on_update(method: str, params: dict) -> None:
        assert method == "session/update"
        updates.append(params["update"])

    session = await AcpSession.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        env={**os.environ, "FAKE_ACP_STARTUP_UPDATE": "1"},
        notification_handler=on_update,
        timeout=1,
    )
    try:
        await session.client.drain_notifications()
        assert updates == [{
            "sessionUpdate": "available_commands_update",
            "availableCommands": [{"name": "compact"}],
        }]
    finally:
        await session.close()


async def test_load_delivers_replay_before_returning_to_caller() -> None:
    updates: list[str] = []

    async def on_update(method: str, params: dict) -> None:
        assert method == "session/update"
        updates.append(params["update"]["content"]["text"])

    session = await AcpSession.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        external_session_id="fake-session",
        env={**os.environ, "FAKE_ACP_LOAD_REPLAY": "1"},
        notification_handler=on_update,
        timeout=1,
    )
    try:
        assert session.session_id == "fake-session"
        assert updates == ["historical reply"]
    finally:
        await session.close()


async def test_relative_cwd_is_normalized_for_acp_session_requests() -> None:
    session = await AcpSession.open(
        (sys.executable, str(FIXTURE)),
        cwd=".",
        timeout=1,
    )
    try:
        assert session.session_id == "fake-session"
    finally:
        await session.close()


async def test_large_startup_update_burst_drains_in_order() -> None:
    seen: list[str] = []

    async def on_update(_method: str, params: dict) -> None:
        await asyncio.sleep(0.001)
        seen.append(params["update"]["content"]["text"])

    session = await AcpSession.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        env={**os.environ, "FAKE_ACP_BURST_UPDATES": "20"},
        notification_handler=on_update,
        timeout=1,
    )
    try:
        assert seen == [str(index) for index in range(20)]
    finally:
        await session.close()


async def test_history_frame_larger_than_16_mib_is_accepted() -> None:
    sizes: list[int] = []

    async def on_update(_method: str, params: dict) -> None:
        sizes.append(len(params["update"]["content"]["text"]))

    size = 17 * 1024 * 1024
    session = await AcpSession.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        env={**os.environ, "FAKE_ACP_LARGE_UPDATE_BYTES": str(size)},
        notification_handler=on_update,
        timeout=10,
    )
    try:
        assert sizes == [size]
    finally:
        await session.close()


async def test_startup_rejects_unpersisted_notification_failure() -> None:
    async def fail_to_store(_method: str, _params: dict) -> None:
        raise RuntimeError("database unavailable")

    with pytest.raises(AcpProcessExited, match="database unavailable"):
        await AcpSession.open(
            (sys.executable, str(FIXTURE)),
            cwd=FIXTURE.parent,
            env={**os.environ, "FAKE_ACP_STARTUP_UPDATE": "1"},
            notification_handler=fail_to_store,
            timeout=1,
        )


async def test_incompatible_protocol_fails_before_creating_a_session() -> None:
    with pytest.raises(AcpProtocolError, match="protocol version 1"):
        await AcpSession.open(
            (sys.executable, str(FIXTURE)),
            cwd=FIXTURE.parent,
            env={**os.environ, "FAKE_ACP_PROTOCOL_VERSION": "2"},
            timeout=1,
        )


async def test_reopen_requires_some_advertised_method() -> None:
    """An agent advertising NEITHER mechanism cannot reopen a conversation.

    `loadSession` and `sessionCapabilities.resume` are both acceptable routes
    (see `session_reopen_method`); what is rejected is having neither. The
    error names both so the reader does not go looking for a `loadSession`
    flag the agent was never going to send.
    """
    with pytest.raises(AcpProtocolError, match="cannot reopen a session"):
        await AcpSession.open(
            (sys.executable, str(FIXTURE)),
            cwd=FIXTURE.parent,
            external_session_id="fake-session",
            env={**os.environ, "FAKE_ACP_LOAD_SESSION": "0"},
            timeout=1,
        )

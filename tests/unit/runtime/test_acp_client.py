from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
from csm.runtime.acp_client import (
    AcpClient,
    AcpProcessExited,
    AcpProtocolError,
    AcpRemoteError,
    decode_frame,
    encode_frame,
)

FIXTURE = Path(__file__).parents[2] / "fixtures" / "fake_acp_agent.py"


def test_codec_rejects_oversized_and_non_object_frames() -> None:
    with pytest.raises(AcpProtocolError, match="exceeds"):
        encode_frame({"jsonrpc": "2.0", "method": "x", "value": "12345"}, max_bytes=8)
    with pytest.raises(AcpProtocolError, match="JSON object"):
        decode_frame(b"[]\n", max_bytes=1024)


async def test_single_reader_handles_updates_permission_and_prompt_response() -> None:
    updates: list[dict] = []
    permissions: list[dict] = []

    async def on_notification(method: str, params: dict) -> None:
        assert method == "session/update"
        if params["update"]["text"] == "hello":
            await asyncio.sleep(0.02)
        updates.append(params)

    async def on_request(method: str, params: dict) -> dict:
        assert method == "session/request_permission"
        permissions.append(params)
        return {"outcome": {"outcome": "selected", "optionId": "allow_once"}}

    client = AcpClient(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        request_handler=on_request,
        notification_handler=on_notification,
    )
    await client.start()
    try:
        initialized = await client.request(
            "initialize", {"protocolVersion": 1}, timeout=1
        )
        assert initialized["protocolVersion"] == 1
        created = await client.request("session/new", {"cwd": "/tmp"}, timeout=1)
        assert created == {"sessionId": "fake-session"}
        completed = await client.request(
            "session/prompt",
            {"sessionId": "fake-session", "prompt": [{"type": "text", "text": "hi"}]},
            timeout=1,
        )
        assert completed == {"stopReason": "end_turn"}
        await client.drain_notifications()
        assert [u["update"]["text"] for u in updates] == ["hello", " world"]
        assert len(permissions) == 1
    finally:
        await client.close()


async def test_remote_error_is_typed() -> None:
    client = AcpClient((sys.executable, str(FIXTURE)), cwd=FIXTURE.parent)
    await client.start()
    try:
        with pytest.raises(AcpRemoteError) as caught:
            await client.request("unknown/method", timeout=1)
        assert caught.value.code == -32601
    finally:
        await client.close()


async def test_completed_agent_request_failure_surfaces_when_drained() -> None:
    async def on_request(_method: str, _params: dict) -> dict:
        return {"ok": True}

    client = AcpClient(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        request_handler=on_request,
    )
    pending = asyncio.get_running_loop().create_future()
    client._pending[1] = pending
    # With no child started, the reply send fails after the handler runs.
    await client._dispatch({
        "jsonrpc": "2.0",
        "id": 9001,
        "method": "session/request_permission",
        "params": {},
    })
    await asyncio.gather(*tuple(client._handler_tasks), return_exceptions=True)
    await asyncio.sleep(0)
    assert not client._handler_tasks
    with pytest.raises(AcpProcessExited, match="request response failed"):
        await pending
    with pytest.raises(AcpProcessExited, match="request response failed"):
        await client.drain_requests()


async def test_failed_notification_consumer_stops_reader_with_full_queue() -> None:
    client: AcpClient
    queue_filled = asyncio.Event()

    async def reject_notification(_method: str, _params: dict) -> None:
        while client._notifications.qsize() < client._notifications.maxsize:
            await asyncio.sleep(0)
        queue_filled.set()
        raise RuntimeError("cannot persist update")

    client = AcpClient(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        env={**os.environ, "FAKE_ACP_BURST_UPDATES": "40"},
        notification_handler=reject_notification,
    )
    await client.start()
    try:
        await client.request("initialize", {"protocolVersion": 1}, timeout=1)
        with pytest.raises(AcpProcessExited, match="notification handler failed"):
            await asyncio.wait_for(
                client.request("session/new", {"cwd": "/tmp"}), 2
            )
        assert queue_filled.is_set()
        assert client._reader_task is not None
        await asyncio.wait_for(
            asyncio.gather(client._reader_task, return_exceptions=True), 1
        )
        assert client._reader_task.done()
    finally:
        await client.close()


async def test_cancelling_local_request_keeps_transport_usable() -> None:
    permission_received = asyncio.Event()
    release_permission = asyncio.Event()

    async def on_request(_method: str, _params: dict) -> dict:
        permission_received.set()
        await release_permission.wait()
        return {"outcome": {"outcome": "cancelled"}}

    client = AcpClient(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        request_handler=on_request,
    )
    await client.start()
    try:
        await client.request("initialize", {"protocolVersion": 1}, timeout=1)
        await client.request("session/new", {"cwd": "/tmp"}, timeout=1)
        pending = asyncio.create_task(client.request(
            "session/prompt",
            {"sessionId": "fake-session", "prompt": [{"type": "text", "text": "hi"}]},
        ))
        await asyncio.wait_for(permission_received.wait(), 1)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not client._pending
        assert await client.request("session/new", {"cwd": "/tmp"}, timeout=1) == {
            "sessionId": "fake-session"
        }
    finally:
        release_permission.set()
        await client.close()


async def test_close_reaps_an_acp_child_that_ignores_termination(tmp_path) -> None:
    client = AcpClient(
        (
            sys.executable,
            "-c",
            "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
        ),
        cwd=tmp_path,
    )
    await client.start()
    # Give the child time to install its SIGTERM handler before closing stdin.
    await asyncio.sleep(0.1)
    await client.close(timeout=0.05)
    assert client.returncode is not None

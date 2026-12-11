"""ACP session bootstrap shared by catalogue-backed agents.

The transport owns stdio framing. This layer performs the ACP handshake and
opens one external conversation, leaving process and persistence ownership to
the caller. It never sends an agent prompt during startup.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from csm.runtime.acp_client import (
    AcpClient,
    AcpProtocolError,
    NotificationHandler,
    RequestHandler,
)


def session_reopen_method(capabilities: Mapping[str, Any]) -> str | None:
    """Which ACP call reopens an existing conversation, if any.

    Two shapes exist in the wild, and they are NOT interchangeable:

    - `session/load` — the ACP v1 standard. Signalled by a top-level
      `loadSession: true`, and it **replays the whole history** as
      `session/update` notifications that the client persists.
    - `session/resume` — the newer `sessionCapabilities.resume` extension
      (DeepSeek Harness advertises this and *not* `loadSession`). It restores
      the agent's state **without replaying anything**, so no updates arrive.

    Preference order is deliberate: `load` first, because a client that can
    replay history gets a filled-in transcript for free, while `resume` leaves
    the local view to be reconstructed some other way. Only when neither is
    advertised is reopening impossible, and the caller must say so.

    Reading `sessionCapabilities` defensively matters: agents are free to send
    it as any non-object, and a malformed value must not crash the handshake
    for the agents that do support `loadSession`.
    """
    if capabilities.get("loadSession") is True:
        return "session/load"
    session_caps = capabilities.get("sessionCapabilities")
    if isinstance(session_caps, Mapping) and "resume" in session_caps:
        return "session/resume"
    return None


class AcpSession:
    """One initialized ACP process bound to one external session id."""

    def __init__(
        self,
        client: AcpClient,
        session_id: str,
        agent_capabilities: Mapping[str, Any],
        session_info: Mapping[str, Any],
        auth_methods: Sequence[Mapping[str, Any]],
        reopen_method: str | None = None,
    ) -> None:
        self.client = client
        self.session_id = session_id
        self.agent_capabilities = dict(agent_capabilities)
        self.session_info = dict(session_info)
        self.auth_methods = tuple(dict(method) for method in auth_methods)
        self.protocol_version = 1
        # How this conversation was opened, when it was not a fresh
        # `session/new` — `"session/load"` or `"session/resume"`. The
        # difference is observable and load-bearing: `load` replays the whole
        # history as `session/update` notifications the client persists,
        # while `resume` restores the agent's state WITHOUT replaying it, so
        # nothing arrives to project. Persistence callers must not assume a
        # reopened ACP session will fill in earlier turns.
        self.reopen_method = reopen_method

    @classmethod
    async def open(
        cls,
        command: Sequence[str],
        *,
        cwd: str | Path,
        external_session_id: str | None = None,
        env: Mapping[str, str] | None = None,
        request_handler: RequestHandler | None = None,
        notification_handler: NotificationHandler | None = None,
        timeout: float = 120.0,
    ) -> AcpSession:
        """Start an ACP child and create or load its conversation.

        Authentication is expected to be configured in the CLI already. A
        remote ``auth_required`` error is surfaced to the caller so the UI can
        explain which CLI login is needed; this layer does not launch a login
        flow inside the server process.
        """
        if external_session_id is not None and not external_session_id.strip():
            raise ValueError("external_session_id cannot be blank when loading")
        # ACP requires the working directory in session/new and session/load
        # to be absolute, even when the process launcher received a relative
        # path from a caller.
        cwd = Path(cwd).expanduser().absolute()
        handlers: dict[str, Any] = {}
        if request_handler is not None:
            handlers["request_handler"] = request_handler
        if notification_handler is not None:
            handlers["notification_handler"] = notification_handler
        client = AcpClient(command, cwd=cwd, env=env, **handlers)
        await client.start()
        try:
            client_capabilities: dict[str, Any] = {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            }
            if request_handler is not None:
                client_capabilities["elicitation"] = {"form": {}}
            initialized = await client.request("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": client_capabilities,
                "clientInfo": {"name": "CSM", "version": "1.0"},
            }, timeout=timeout)
            if not isinstance(initialized, dict) or initialized.get("protocolVersion") != 1:
                raise AcpProtocolError("agent did not negotiate ACP protocol version 1")
            capabilities = initialized.get("agentCapabilities") or {}
            if not isinstance(capabilities, dict):
                raise AcpProtocolError("ACP agentCapabilities must be an object")
            auth_methods = initialized.get("authMethods") or []
            if not isinstance(auth_methods, list) or not all(
                isinstance(method, dict) for method in auth_methods
            ):
                raise AcpProtocolError("ACP authMethods must be a list of objects")
            params: dict[str, Any] = {"cwd": str(cwd), "mcpServers": []}
            method = "session/new"
            if external_session_id is not None:
                method = session_reopen_method(capabilities)
                if method is None:
                    raise AcpProtocolError(
                        "ACP agent cannot reopen a session: it advertises neither "
                        "loadSession nor sessionCapabilities.resume"
                    )
                params["sessionId"] = external_session_id
            opened = await client.request(method, params, timeout=timeout)
            if not isinstance(opened, dict):
                raise AcpProtocolError(f"{method} returned no result object")
            if external_session_id is None:
                raw_id = opened.get("sessionId")
                if not isinstance(raw_id, str) or not raw_id.strip():
                    raise AcpProtocolError("session/new returned no sessionId")
                session_id = raw_id.strip()
            else:
                # ACP v1 session/load completes with {} after replaying its
                # history. Some agents echo the id; accept that only when it
                # matches the requested conversation exactly.
                returned_id = opened.get("sessionId")
                if returned_id is not None and returned_id != external_session_id:
                    raise AcpProtocolError(f"{method} returned a different sessionId")
                session_id = external_session_id
            # The ACP v1 load response follows history replay notifications.
            # The stdout reader queues those notifications, so wait for their
            # handlers before exposing a restored session to its caller.
            await client.drain_notifications()
            return cls(
                client, session_id, capabilities, opened, auth_methods,
                reopen_method=None if external_session_id is None else method,
            )
        except BaseException:
            await client.close()
            raise

    async def close(self) -> None:
        await self.client.close()


__all__ = ["AcpSession", "session_reopen_method"]

"""One managed ACP conversation bound to CSM's durable identity spine."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from csm.models import RuntimeInteraction
from csm.runtime.acp_client import AcpProcessExited, AcpProtocolError, AcpRemoteError
from csm.runtime.acp_interactions import AcpInteractionBroker
from csm.runtime.acp_projection import AcpProjection
from csm.runtime.acp_session import AcpSession
from csm.runtime.acp_usage import AcpSessionUsage, AcpUsageTracker, parse_turn_usage
from csm.runtime.contracts import CommandState, IngestMode
from csm.runtime.store import ConversationStore

log = logging.getLogger(__name__)

MetadataHandler = Callable[[str, dict[str, Any], IngestMode], Awaitable[None]]
PendingInteractionHandler = Callable[[RuntimeInteraction], Awaitable[None]]
InteractionsReadyHandler = Callable[[AcpInteractionBroker], Awaitable[None]]


class AcpConversationRuntime:
    """Owns one ACP child, its projection, and its pending interactions."""

    def __init__(
        self,
        session: AcpSession,
        projection: AcpProjection,
        interactions: AcpInteractionBroker,
        store: ConversationStore,
        usage_tracker: AcpUsageTracker,
    ) -> None:
        self.session = session
        self.projection = projection
        self.interactions = interactions
        self._store = store
        self._usage_tracker = usage_tracker
        self._prompt_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._closed = False

    @property
    def session_id(self) -> str:
        return self.session.session_id

    @property
    def pid(self) -> int | None:
        return self.session.client.pid

    @property
    def session_usage(self) -> dict[str, int | float | str | None] | None:
        latest = self._usage_tracker.latest
        return latest.as_dict() if latest is not None else None

    @classmethod
    async def open(
        cls,
        command: Sequence[str],
        *,
        cwd: str | Path,
        store: ConversationStore,
        conversation_id: str,
        binding_id: str,
        runtime_epoch: int,
        external_session_id: str | None = None,
        env: Mapping[str, str] | None = None,
        on_metadata: MetadataHandler | None = None,
        on_pending_interaction: PendingInteractionHandler | None = None,
        on_interactions_ready: InteractionsReadyHandler | None = None,
        timeout: float = 120.0,
    ) -> AcpConversationRuntime:
        historical = external_session_id is not None
        await store.reconcile_previous_runtime(
            conversation_id=conversation_id,
            binding_id=binding_id,
            runtime_epoch=runtime_epoch,
        )
        projection = await AcpProjection.create(
            store,
            conversation_id=conversation_id,
            binding_id=binding_id,
            runtime_epoch=runtime_epoch,
            external_session_id=external_session_id,
            historical=historical,
        )
        interactions = AcpInteractionBroker(
            store,
            conversation_id=conversation_id,
            binding_id=binding_id,
            runtime_epoch=runtime_epoch,
            external_session_id=external_session_id,
            on_pending=on_pending_interaction,
        )
        usage_tracker = AcpUsageTracker()

        async def on_notification(method: str, params: dict[str, Any]) -> None:
            ingest_mode = (
                IngestMode.HISTORICAL if projection.historical else IngestMode.LIVE
            )
            await projection.on_notification(method, params)
            usage = usage_tracker.observe(method, params)
            if usage is not None and ingest_mode is IngestMode.LIVE:
                await store.set_session_usage(
                    conversation_id=conversation_id,
                    binding_id=binding_id,
                    runtime_epoch=runtime_epoch,
                    usage=usage.as_dict(),
                )
            if on_metadata is not None:
                await on_metadata(method, params, ingest_mode)

        try:
            # An agent may ask for permission while session/new or
            # session/load is still pending. Publish the broker before the
            # bootstrap RPC so a client can answer that startup request.
            if on_interactions_ready is not None:
                await on_interactions_ready(interactions)
            session = await AcpSession.open(
                command,
                cwd=cwd,
                external_session_id=external_session_id,
                env=env,
                request_handler=interactions.handle_request,
                notification_handler=on_notification,
                timeout=timeout,
            )
            await projection.bind_external_session_id(session.session_id)
            interactions.bind_external_session_id(session.session_id)
            if historical:
                await projection.finish_replay()
                stored_usage = await store.get_session_usage(conversation_id)
                if stored_usage is not None:
                    usage_tracker.latest = AcpSessionUsage(**stored_usage)
            return cls(session, projection, interactions, store, usage_tracker)
        except BaseException:
            await interactions.close()
            if "session" in locals():
                await session.close()
            raise

    async def submit_prompt(
        self, text: str, *, client_msg_id: str
    ) -> tuple[dict[str, Any], asyncio.Task[dict[str, Any]] | None]:
        """Persist a prompt receipt before dispatching it in the background."""
        if not text.strip() or not client_msg_id:
            raise ValueError("nonempty text and client_msg_id are required")
        if self._closed:
            raise AcpProcessExited("ACP runtime is closed")
        receipt = await self._store.accept_command(
            conversation_id=self.projection.conversation_id,
            binding_id=self.projection.binding_id,
            runtime_epoch=self.projection.runtime_epoch,
            client_msg_id=client_msg_id,
            kind="prompt",
            payload={"text": text},
        )
        command = receipt.command
        if receipt.deduplicated:
            return ({
                "deduplicated": True,
                "command_id": command.id,
                "state": command.state,
            }, None)
        task = asyncio.create_task(self._execute_prompt(text, command.id))
        return ({
            "deduplicated": False,
            "command_id": command.id,
            "state": CommandState.ACCEPTED.value,
        }, task)

    async def prompt(self, text: str, *, client_msg_id: str) -> dict[str, Any]:
        """Durably submit one turn and wait for its ACP prompt response."""
        receipt, task = await self.submit_prompt(text, client_msg_id=client_msg_id)
        if task is None:
            return receipt
        return await task

    async def _execute_prompt(self, text: str, command_id: str) -> dict[str, Any]:
        async with self._prompt_lock:
            turn_id: str | None = None
            command_state = CommandState.ACCEPTED
            try:
                if self._closed:
                    raise AcpProcessExited("ACP runtime is closed")
                self.interactions.begin_turn()
                turn_id = await self.projection.begin_prompt(text)
                await self._store.transition_command(
                    command_id,
                    expected=CommandState.ACCEPTED,
                    target=CommandState.DISPATCHING,
                )
                command_state = CommandState.DISPATCHING

                async def mark_sent() -> None:
                    nonlocal command_state
                    await self._store.transition_command(
                        command_id,
                        expected=CommandState.DISPATCHING,
                        target=CommandState.DISPATCHED,
                    )
                    command_state = CommandState.DISPATCHED

                result = await self.session.client.request(
                    "session/prompt",
                    {
                        "sessionId": self.session_id,
                        "prompt": [{"type": "text", "text": text}],
                    },
                    on_sent=mark_sent,
                )
                if not isinstance(result, dict) or not isinstance(
                    result.get("stopReason"), str
                ):
                    raise AcpProtocolError("session/prompt returned no stopReason")
                # A prompt response ends the turn even if an agent request was
                # still in flight. Resolve it before draining request tasks.
                await self.interactions.cancel_pending()
                await self.session.client.drain_notifications()
                await self.session.client.drain_requests()
                normalized_usage = parse_turn_usage(result.get("usage"))
                raw_usage = result.get("usage")
                await self.projection.finish_prompt(
                    result["stopReason"],
                    turn_usage=(
                        normalized_usage.as_dict()
                        if normalized_usage is not None else None
                    ),
                    raw_usage=raw_usage if isinstance(raw_usage, dict) else None,
                )
                await self._store.transition_command(
                    command_id,
                    expected=CommandState.DISPATCHED,
                    target=CommandState.OBSERVED,
                )
                return {
                    "deduplicated": False,
                    "command_id": command_id,
                    "turn_id": turn_id,
                    "stop_reason": result["stopReason"],
                    "usage": result.get("usage"),
                    "turn_usage": (
                        normalized_usage.as_dict()
                        if normalized_usage is not None else None
                    ),
                }
            except BaseException as exc:
                if isinstance(exc, asyncio.CancelledError):
                    # The prompt result will no longer be observed by this
                    # task. Reap the child before another prompt can start.
                    try:
                        await self.cancel()
                    except Exception:
                        log.exception("failed to cancel ACP prompt after local task cancellation")
                    try:
                        await self.close()
                    except Exception:
                        log.exception("failed to close ACP runtime after local task cancellation")
                try:
                    await self.interactions.cancel_pending()
                except Exception:
                    log.exception("failed to resolve ACP interactions after prompt error")
                try:
                    await self.session.client.drain_notifications()
                except Exception:
                    log.exception("failed to drain ACP notifications after prompt error")
                try:
                    await self.session.client.drain_requests()
                except Exception:
                    log.exception("failed to drain ACP requests after prompt error")
                if turn_id is not None:
                    try:
                        await self.projection.finish_prompt(
                            "error" if isinstance(exc, AcpRemoteError) else "interrupted"
                        )
                    except Exception:
                        log.exception("failed to finalize ACP turn after prompt error")
                try:
                    await self._store.transition_command(
                        command_id,
                        expected=command_state,
                        target=(
                            CommandState.FAILED
                            if command_state is CommandState.ACCEPTED
                            or isinstance(exc, AcpRemoteError)
                            else CommandState.AMBIGUOUS
                        ),
                        error=str(exc)[:1000],
                    )
                except Exception:
                    log.exception("failed to mark ACP command after prompt error")
                raise

    async def cancel(self) -> None:
        """Request cancellation; prompt completion supplies the final state."""
        try:
            await self.session.client.notify(
                "session/cancel", {"sessionId": self.session_id}
            )
        finally:
            await self.interactions.cancel_pending()

    async def close(self) -> None:
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
            await self.interactions.close()
            await self.session.close()

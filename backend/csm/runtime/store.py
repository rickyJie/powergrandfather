"""Transactional canonical conversation store.

The store owns identity checks and monotonic updates. Protocol adapters hand it
source mutations; they never update titles, unread state or notification state
directly.
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from functools import wraps
from typing import Any, Literal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from csm.models import (
    Conversation,
    ConversationChange,
    ConversationItem,
    ConversationTurn,
    RuntimeBinding,
    RuntimeCommand,
    RuntimeInteraction,
    Session,
    SourceUpdateReceipt,
)
from csm.models.session import SessionStatus
from csm.runtime.contracts import (
    CommandState,
    IngestMode,
    InteractionState,
    ItemMutation,
    ItemOperation,
    ItemPhase,
    SourceIdentity,
    TurnState,
    can_transition_turn,
)
from csm.utils.time import now_utc_naive


class RuntimeIdentityError(RuntimeError):
    """A frame/command targets the wrong binding, epoch or conversation."""


class IdempotencyConflict(RuntimeError):
    """One client id was reused for a different command payload."""


class StaleInteraction(RuntimeError):
    """An interaction answer failed its binding/epoch/revision CAS."""


@dataclass(frozen=True, slots=True)
class ApplyResult:
    status: Literal["applied", "duplicate", "stale"]
    stream_seq: int | None = None
    item_id: str | None = None


@dataclass(frozen=True, slots=True)
class ExistingItemSnapshot:
    id: str
    turn_id: str | None
    kind: str
    role: str | None
    phase: str
    revision: int
    content: dict[str, Any]
    source_ref: str | None


@dataclass(frozen=True, slots=True)
class HistoryPage:
    """One canonical page plus the change cursor captured before its reads."""

    stream_seq: int
    items: tuple[ConversationItem, ...]
    turns: tuple[ConversationTurn, ...]
    next_before_ordinal: int | None
    session_usage: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class CommandReceipt:
    command: RuntimeCommand
    deduplicated: bool


_COMMAND_TRANSITIONS: dict[CommandState, frozenset[CommandState]] = {
    CommandState.ACCEPTED: frozenset({CommandState.DISPATCHING, CommandState.FAILED}),
    CommandState.DISPATCHING: frozenset({
        CommandState.DISPATCHED,
        CommandState.FAILED,
        CommandState.AMBIGUOUS,
    }),
    CommandState.DISPATCHED: frozenset({
        CommandState.OBSERVED,
        CommandState.FAILED,
        CommandState.AMBIGUOUS,
    }),
    CommandState.OBSERVED: frozenset(),
    CommandState.FAILED: frozenset(),
    CommandState.AMBIGUOUS: frozenset(),
}


def _serialized_write(method):
    """Avoid SQLite read-to-write upgrade races within one runtime owner."""
    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        async with self._write_lock:
            return await method(self, *args, **kwargs)
    return wrapped


class ConversationStore:
    def __init__(self, sessionmaker: async_sessionmaker) -> None:
        self._sm = sessionmaker
        self._write_lock = asyncio.Lock()

    @staticmethod
    async def _binding(
        db,
        *,
        binding_id: str,
        runtime_epoch: int,
        conversation_id: str | None = None,
    ) -> RuntimeBinding:
        binding = await db.get(RuntimeBinding, binding_id)
        if binding is None:
            raise RuntimeIdentityError(f"unknown runtime binding: {binding_id}")
        if binding.runtime_epoch != runtime_epoch:
            raise RuntimeIdentityError(
                f"stale runtime epoch: expected {binding.runtime_epoch}, got {runtime_epoch}"
            )
        if conversation_id and binding.conversation_id != conversation_id:
            raise RuntimeIdentityError("binding does not belong to conversation")
        latest_epoch = await db.scalar(
            select(func.max(RuntimeBinding.runtime_epoch)).where(
                RuntimeBinding.conversation_id == binding.conversation_id
            )
        )
        if latest_epoch != runtime_epoch:
            raise RuntimeIdentityError("stale runtime binding")
        return binding

    @_serialized_write
    async def apply_item(
        self,
        source: SourceIdentity,
        mutation: ItemMutation,
        *,
        source_name: str | None = None,
        source_ref: str | None = None,
        preview_text: str | None = None,
    ) -> ApplyResult:
        """Apply one idempotent item mutation and allocate a durable stream seq."""

        async with self._sm() as db:
            await self._binding(
                db,
                binding_id=source.binding_id,
                runtime_epoch=source.runtime_epoch,
                conversation_id=mutation.conversation_id,
            )
            receipt_id = str(uuid.uuid4())
            inserted = await db.scalar(
                sqlite_insert(SourceUpdateReceipt)
                .values(
                    id=receipt_id,
                    binding_id=source.binding_id,
                    runtime_epoch=source.runtime_epoch,
                    source_update_id=source.source_update_id,
                    ingest_mode=source.ingest_mode.value,
                    result="processing",
                    received_at=now_utc_naive(),
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        "binding_id", "runtime_epoch", "source_update_id"
                    ]
                )
                .returning(SourceUpdateReceipt.id)
            )
            if inserted is None:
                await db.rollback()
                return ApplyResult(status="duplicate", item_id=mutation.item_id)

            item = await db.get(ConversationItem, mutation.item_id)
            if item is not None and item.conversation_id != mutation.conversation_id:
                raise RuntimeIdentityError("item id belongs to another conversation")
            if (
                item is not None and mutation.revision <= item.revision
            ) or (item is None and mutation.operation is ItemOperation.TOMBSTONE):
                await db.execute(
                    update(SourceUpdateReceipt)
                    .where(SourceUpdateReceipt.id == receipt_id)
                    .values(result="stale")
                )
                await db.commit()
                return ApplyResult(status="stale", item_id=mutation.item_id)

            now = now_utc_naive()
            if item is None:
                ordinal = int(await db.scalar(
                    select(func.max(ConversationItem.ordinal)).where(
                        ConversationItem.conversation_id == mutation.conversation_id
                    )
                ) or 0) + 1
                item = ConversationItem(
                    id=mutation.item_id,
                    conversation_id=mutation.conversation_id,
                    turn_id=mutation.turn_id,
                    kind=mutation.kind,
                    role=mutation.role,
                    scope=mutation.scope,
                    phase=mutation.phase.value,
                    revision=mutation.revision,
                    ordinal=ordinal,
                    content=dict(mutation.content),
                    preview_text=preview_text,
                    source=source_name,
                    source_ref=source_ref,
                    created_at=now,
                    updated_at=now,
                )
                db.add(item)
            else:
                item.turn_id = mutation.turn_id
                item.kind = mutation.kind
                item.role = mutation.role
                item.scope = mutation.scope
                item.phase = mutation.phase.value
                item.revision = mutation.revision
                item.content = dict(mutation.content)
                item.preview_text = preview_text
                item.source = source_name or item.source
                item.source_ref = source_ref or item.source_ref
                item.updated_at = now

            if mutation.operation is ItemOperation.TOMBSTONE:
                item.content = {}
                item.deleted_at = now
            if mutation.phase in {
                ItemPhase.COMPLETE,
                ItemPhase.FAILED,
                ItemPhase.CANCELLED,
                ItemPhase.INTERRUPTED,
            }:
                item.final_at = now

            next_value = await db.scalar(
                update(Conversation)
                .where(Conversation.id == mutation.conversation_id)
                .values(next_stream_seq=Conversation.next_stream_seq + 1)
                .returning(Conversation.next_stream_seq)
            )
            if next_value is None:
                raise RuntimeIdentityError("conversation does not exist")
            stream_seq = int(next_value) - 1
            db.add(ConversationChange(
                conversation_id=mutation.conversation_id,
                stream_seq=stream_seq,
                change_type=f"item.{mutation.operation.value}",
                item_id=mutation.item_id,
                turn_id=mutation.turn_id,
                payload={
                    "revision": mutation.revision,
                    "phase": mutation.phase.value,
                    "kind": mutation.kind,
                    "role": mutation.role,
                    "scope": mutation.scope,
                    "ordinal": item.ordinal,
                    "turn_id": mutation.turn_id,
                    "parent_item_id": item.parent_item_id,
                    "preview_text": item.preview_text,
                    "content": dict(item.content),
                    "ingest_mode": source.ingest_mode.value,
                },
            ))
            await db.execute(
                update(SourceUpdateReceipt)
                .where(SourceUpdateReceipt.id == receipt_id)
                .values(result="applied")
            )
            await db.commit()
            return ApplyResult(
                status="applied", stream_seq=stream_seq, item_id=mutation.item_id
            )

    async def existing_item_ids(self, conversation_id: str) -> set[str]:
        """Snapshot canonical ids before an ACP history replay begins."""
        async with self._sm() as db:
            return set((await db.scalars(
                select(ConversationItem.id).where(
                    ConversationItem.conversation_id == conversation_id
                )
            )).all())

    async def existing_acp_items(
        self, conversation_id: str
    ) -> list[ExistingItemSnapshot]:
        """Snapshot ACP items in canonical order for content-aware replay matching."""
        async with self._sm() as db:
            rows = (await db.scalars(
                select(ConversationItem).where(
                    ConversationItem.conversation_id == conversation_id,
                    ConversationItem.source == "acp",
                ).order_by(ConversationItem.ordinal)
            )).all()
            return [ExistingItemSnapshot(
                id=row.id,
                turn_id=row.turn_id,
                kind=row.kind,
                role=row.role,
                phase=row.phase,
                revision=row.revision,
                content=dict(row.content),
                source_ref=row.source_ref,
            ) for row in rows]

    async def existing_turn_ids(self, conversation_id: str) -> set[str]:
        """Snapshot turn ids so a partial replay cannot reuse a live turn."""
        async with self._sm() as db:
            return set((await db.scalars(
                select(ConversationTurn.id).where(
                    ConversationTurn.conversation_id == conversation_id
                )
            )).all())

    @_serialized_write
    async def set_session_usage(
        self,
        *,
        conversation_id: str,
        binding_id: str,
        runtime_epoch: int,
        usage: dict[str, Any],
    ) -> None:
        """Store context/cumulative cost as a snapshot, never a token charge."""
        async with self._sm() as db:
            await self._binding(
                db,
                binding_id=binding_id,
                runtime_epoch=runtime_epoch,
                conversation_id=conversation_id,
            )
            conversation = await db.get(Conversation, conversation_id)
            if conversation is None:
                raise RuntimeIdentityError("conversation does not exist")
            if conversation.session_usage == usage:
                return
            conversation.session_usage = dict(usage)
            conversation.session_usage_at = now_utc_naive()
            next_value = await db.scalar(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(next_stream_seq=Conversation.next_stream_seq + 1)
                .returning(Conversation.next_stream_seq)
            )
            assert next_value is not None
            db.add(ConversationChange(
                conversation_id=conversation_id,
                stream_seq=int(next_value) - 1,
                change_type="usage.update",
                payload={"usage": dict(usage), "ingest_mode": IngestMode.LIVE.value},
            ))
            await db.commit()

    async def get_session_usage(self, conversation_id: str) -> dict[str, Any] | None:
        async with self._sm() as db:
            value = await db.scalar(
                select(Conversation.session_usage).where(Conversation.id == conversation_id)
            )
            return dict(value) if isinstance(value, dict) else None

    async def pending_interactions(
        self, conversation_id: str
    ) -> list[RuntimeInteraction]:
        """Only the latest binding can offer a live question to clients."""
        async with self._sm() as db:
            latest_epoch = await db.scalar(
                select(func.max(RuntimeBinding.runtime_epoch)).where(
                    RuntimeBinding.conversation_id == conversation_id
                )
            )
            if latest_epoch is None:
                return []
            return list((await db.scalars(
                select(RuntimeInteraction)
                .join(RuntimeBinding, RuntimeInteraction.binding_id == RuntimeBinding.id)
                .join(Session, RuntimeBinding.session_id == Session.id)
                .where(
                    RuntimeInteraction.conversation_id == conversation_id,
                    RuntimeInteraction.runtime_epoch == latest_epoch,
                    RuntimeInteraction.state == InteractionState.PENDING.value,
                    Session.status.in_([
                        SessionStatus.STARTING,
                        SessionStatus.RUNNING,
                        SessionStatus.IDLE,
                        SessionStatus.WAITING_INPUT,
                        SessionStatus.WAITING_AUTH,
                    ]),
                    Session.superseded_by.is_(None),
                )
                .order_by(RuntimeInteraction.created_at, RuntimeInteraction.id)
            )).all())

    async def recent_commands(
        self, conversation_id: str, *, limit: int = 50
    ) -> list[RuntimeCommand]:
        """Expose durable prompt receipts after a client reconnects."""
        if limit < 1 or limit > 200:
            raise ValueError("limit must be between 1 and 200")
        async with self._sm() as db:
            return list((await db.scalars(
                select(RuntimeCommand)
                .where(RuntimeCommand.conversation_id == conversation_id)
                .order_by(RuntimeCommand.created_at.desc(), RuntimeCommand.id.desc())
                .limit(limit)
            )).all())

    @_serialized_write
    async def reconcile_previous_runtime(
        self,
        *,
        conversation_id: str,
        binding_id: str,
        runtime_epoch: int,
    ) -> None:
        """Close unresolved rows left by older processes before session/load."""
        async with self._sm() as db:
            await self._binding(
                db,
                binding_id=binding_id,
                runtime_epoch=runtime_epoch,
                conversation_id=conversation_id,
            )
            now = now_utc_naive()
            async def emit(
                change_type: str,
                payload: dict[str, Any],
                *,
                turn_id: str | None = None,
            ) -> None:
                next_value = await db.scalar(
                    update(Conversation)
                    .where(Conversation.id == conversation_id)
                    .values(next_stream_seq=Conversation.next_stream_seq + 1)
                    .returning(Conversation.next_stream_seq)
                )
                assert next_value is not None
                db.add(ConversationChange(
                    conversation_id=conversation_id,
                    stream_seq=int(next_value) - 1,
                    change_type=change_type,
                    turn_id=turn_id,
                    payload={**payload, "ingest_mode": IngestMode.HISTORICAL.value},
                ))

            old = (
                RuntimeCommand.conversation_id == conversation_id,
                RuntimeCommand.runtime_epoch < runtime_epoch,
            )
            failed_commands = (await db.execute(
                update(RuntimeCommand)
                .where(*old, RuntimeCommand.state == CommandState.ACCEPTED.value)
                .values(
                    state=CommandState.FAILED.value,
                    error="runtime ended before dispatch",
                    updated_at=now,
                )
                .returning(
                    RuntimeCommand.id, RuntimeCommand.client_msg_id,
                    RuntimeCommand.runtime_epoch,
                )
            )).all()
            ambiguous_commands = (await db.execute(
                update(RuntimeCommand)
                .where(*old, RuntimeCommand.state.in_([
                    CommandState.DISPATCHING.value,
                    CommandState.DISPATCHED.value,
                ]))
                .values(
                    state=CommandState.AMBIGUOUS.value,
                    error="runtime ended before result was observed",
                    updated_at=now,
                )
                .returning(
                    RuntimeCommand.id, RuntimeCommand.client_msg_id,
                    RuntimeCommand.runtime_epoch,
                )
            )).all()
            for row in failed_commands:
                await emit("command.update", {
                    "command_id": row.id,
                    "client_msg_id": row.client_msg_id,
                    "state": CommandState.FAILED.value,
                    "error": "runtime ended before dispatch",
                    "runtime_epoch": row.runtime_epoch,
                })
            for row in ambiguous_commands:
                await emit("command.update", {
                    "command_id": row.id,
                    "client_msg_id": row.client_msg_id,
                    "state": CommandState.AMBIGUOUS.value,
                    "error": "runtime ended before result was observed",
                    "runtime_epoch": row.runtime_epoch,
                })
            expired_interactions = (await db.execute(
                update(RuntimeInteraction)
                .where(
                    RuntimeInteraction.conversation_id == conversation_id,
                    RuntimeInteraction.runtime_epoch < runtime_epoch,
                    RuntimeInteraction.state == InteractionState.PENDING.value,
                )
                .values(
                    state=InteractionState.EXPIRED.value,
                    revision=RuntimeInteraction.revision + 1,
                    resolved_at=now,
                )
                .returning(RuntimeInteraction.id, RuntimeInteraction.revision)
            )).all()
            for row in expired_interactions:
                await emit("interaction.update", {
                    "interaction_id": row.id,
                    "revision": row.revision,
                    "state": InteractionState.EXPIRED.value,
                })
            failed_turns = (await db.execute(
                update(ConversationTurn)
                .where(
                    ConversationTurn.conversation_id == conversation_id,
                    ConversationTurn.runtime_epoch < runtime_epoch,
                    ConversationTurn.state == TurnState.QUEUED.value,
                )
                .values(state=TurnState.FAILED.value, ended_at=now)
                .returning(ConversationTurn.id)
            )).all()
            interrupted_turns = (await db.execute(
                update(ConversationTurn)
                .where(
                    ConversationTurn.conversation_id == conversation_id,
                    ConversationTurn.runtime_epoch < runtime_epoch,
                    ConversationTurn.state == TurnState.RUNNING.value,
                )
                .values(state=TurnState.INTERRUPTED.value, ended_at=now)
                .returning(ConversationTurn.id)
            )).all()
            for row in failed_turns:
                await emit("turn.update", {"state": TurnState.FAILED.value}, turn_id=row.id)
            for row in interrupted_turns:
                await emit(
                    "turn.update", {"state": TurnState.INTERRUPTED.value},
                    turn_id=row.id,
                )
            unfinished_items = (await db.scalars(
                select(ConversationItem)
                .join(ConversationTurn, ConversationItem.turn_id == ConversationTurn.id)
                .where(
                    ConversationItem.conversation_id == conversation_id,
                    ConversationItem.phase == ItemPhase.STREAMING.value,
                    ConversationTurn.runtime_epoch < runtime_epoch,
                )
                .order_by(ConversationItem.ordinal)
            )).all()
            for item in unfinished_items:
                item.phase = ItemPhase.INTERRUPTED.value
                item.revision += 1
                item.final_at = now
                next_value = await db.scalar(
                    update(Conversation)
                    .where(Conversation.id == conversation_id)
                    .values(next_stream_seq=Conversation.next_stream_seq + 1)
                    .returning(Conversation.next_stream_seq)
                )
                assert next_value is not None
                db.add(ConversationChange(
                    conversation_id=conversation_id,
                    stream_seq=int(next_value) - 1,
                    change_type="item.upsert",
                    item_id=item.id,
                    turn_id=item.turn_id,
                    payload={
                        "revision": item.revision,
                        "phase": item.phase,
                        "kind": item.kind,
                        "role": item.role,
                        "scope": item.scope,
                        "content": dict(item.content),
                        "ingest_mode": IngestMode.HISTORICAL.value,
                    },
                ))
            await db.commit()

    @_serialized_write
    async def ensure_turn(
        self,
        *,
        turn_id: str,
        conversation_id: str,
        binding_id: str,
        runtime_epoch: int,
        historical: bool,
    ) -> ConversationTurn:
        """Create one turn; replay of an already materialized turn is a no-op."""
        async with self._sm() as db:
            await self._binding(
                db,
                binding_id=binding_id,
                runtime_epoch=runtime_epoch,
                conversation_id=conversation_id,
            )
            existing = await db.get(ConversationTurn, turn_id)
            if existing is not None:
                if existing.conversation_id != conversation_id:
                    raise RuntimeIdentityError("turn id belongs to another conversation")
                if not historical and (
                    existing.binding_id != binding_id
                    or existing.runtime_epoch != runtime_epoch
                ):
                    raise RuntimeIdentityError("live turn belongs to another runtime binding")
                return existing
            now = now_utc_naive()
            turn = ConversationTurn(
                id=turn_id,
                conversation_id=conversation_id,
                binding_id=binding_id,
                runtime_epoch=runtime_epoch,
                state=(TurnState.COMPLETED if historical else TurnState.RUNNING).value,
                created_at=now,
                started_at=now,
                ended_at=now if historical else None,
            )
            db.add(turn)
            next_value = await db.scalar(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(next_stream_seq=Conversation.next_stream_seq + 1)
                .returning(Conversation.next_stream_seq)
            )
            assert next_value is not None
            db.add(ConversationChange(
                conversation_id=conversation_id,
                stream_seq=int(next_value) - 1,
                change_type="turn.created",
                turn_id=turn_id,
                payload={
                    "state": turn.state,
                    "runtime_epoch": runtime_epoch,
                    "ingest_mode": (
                        IngestMode.HISTORICAL.value if historical else IngestMode.LIVE.value
                    ),
                },
            ))
            await db.commit()
            return turn

    @_serialized_write
    async def finish_turn(
        self,
        turn_id: str,
        target: TurnState,
        *,
        binding_id: str,
        runtime_epoch: int,
        turn_usage: dict[str, Any] | None = None,
        raw_usage: dict[str, Any] | None = None,
    ) -> None:
        """Finish a live ACP turn once; repeated completion is idempotent."""
        if not target.terminal:
            raise ValueError("target turn state must be terminal")
        async with self._sm() as db:
            turn = await db.get(ConversationTurn, turn_id)
            if turn is None:
                raise RuntimeIdentityError("unknown turn")
            await self._binding(
                db,
                binding_id=binding_id,
                runtime_epoch=runtime_epoch,
                conversation_id=turn.conversation_id,
            )
            if turn.binding_id != binding_id or turn.runtime_epoch != runtime_epoch:
                raise RuntimeIdentityError("turn belongs to another runtime binding")
            current = TurnState(turn.state)
            if current is target:
                return
            if not can_transition_turn(current, target):
                raise RuntimeIdentityError(
                    f"illegal turn transition: {current.value} -> {target.value}"
                )
            turn.state = target.value
            turn.ended_at = now_utc_naive()
            turn.turn_usage = dict(turn_usage) if turn_usage is not None else None
            turn.raw_usage = dict(raw_usage) if raw_usage is not None else None
            next_value = await db.scalar(
                update(Conversation)
                .where(Conversation.id == turn.conversation_id)
                .values(next_stream_seq=Conversation.next_stream_seq + 1)
                .returning(Conversation.next_stream_seq)
            )
            assert next_value is not None
            db.add(ConversationChange(
                conversation_id=turn.conversation_id,
                stream_seq=int(next_value) - 1,
                change_type="turn.update",
                turn_id=turn_id,
                payload={
                    "state": turn.state,
                    "runtime_epoch": runtime_epoch,
                    "turn_usage": dict(turn.turn_usage) if turn.turn_usage is not None else None,
                    "raw_usage": dict(turn.raw_usage) if turn.raw_usage is not None else None,
                    "ingest_mode": IngestMode.LIVE.value,
                },
            ))
            await db.commit()

    @_serialized_write
    async def accept_command(
        self,
        *,
        conversation_id: str,
        binding_id: str,
        runtime_epoch: int,
        client_msg_id: str,
        kind: str,
        payload: dict[str, Any],
    ) -> CommandReceipt:
        """Persist before dispatch; retries return the original command."""

        async with self._sm() as db:
            await self._binding(
                db,
                binding_id=binding_id,
                runtime_epoch=runtime_epoch,
                conversation_id=conversation_id,
            )
            command_id = str(uuid.uuid4())
            inserted = await db.scalar(
                sqlite_insert(RuntimeCommand)
                .values(
                    id=command_id,
                    conversation_id=conversation_id,
                    binding_id=binding_id,
                    runtime_epoch=runtime_epoch,
                    client_msg_id=client_msg_id,
                    kind=kind,
                    state=CommandState.ACCEPTED.value,
                    payload=dict(payload),
                    created_at=now_utc_naive(),
                    updated_at=now_utc_naive(),
                )
                .on_conflict_do_nothing(
                    index_elements=["conversation_id", "client_msg_id"]
                )
                .returning(RuntimeCommand.id)
            )
            if inserted is None:
                existing = await db.scalar(select(RuntimeCommand).where(
                    RuntimeCommand.conversation_id == conversation_id,
                    RuntimeCommand.client_msg_id == client_msg_id,
                ))
                if existing is None:
                    raise RuntimeError("command conflict without existing row")
                if existing.kind != kind or existing.payload != payload:
                    raise IdempotencyConflict(
                        "client_msg_id was already used for a different command"
                    )
                await db.commit()
                return CommandReceipt(command=existing, deduplicated=True)
            next_value = await db.scalar(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(next_stream_seq=Conversation.next_stream_seq + 1)
                .returning(Conversation.next_stream_seq)
            )
            assert next_value is not None
            db.add(ConversationChange(
                conversation_id=conversation_id,
                stream_seq=int(next_value) - 1,
                change_type="command.created",
                payload={
                    "command_id": command_id,
                    "client_msg_id": client_msg_id,
                    "kind": kind,
                    "payload": dict(payload),
                    "state": CommandState.ACCEPTED.value,
                    "runtime_epoch": runtime_epoch,
                    "ingest_mode": IngestMode.LIVE.value,
                },
            ))
            await db.commit()
            command = await db.get(RuntimeCommand, command_id)
            assert command is not None
            return CommandReceipt(command=command, deduplicated=False)

    @_serialized_write
    async def transition_command(
        self,
        command_id: str,
        *,
        expected: CommandState,
        target: CommandState,
        error: str | None = None,
    ) -> RuntimeCommand:
        if target not in _COMMAND_TRANSITIONS[expected]:
            raise ValueError(f"illegal command transition: {expected} -> {target}")
        async with self._sm() as db:
            command = await db.get(RuntimeCommand, command_id)
            if command is None:
                raise RuntimeIdentityError("unknown command")
            await self._binding(
                db,
                binding_id=command.binding_id,
                runtime_epoch=command.runtime_epoch,
                conversation_id=command.conversation_id,
            )
            changed = await db.scalar(
                update(RuntimeCommand)
                .where(
                    RuntimeCommand.id == command_id,
                    RuntimeCommand.state == expected.value,
                )
                .values(
                    state=target.value,
                    error=error,
                    updated_at=now_utc_naive(),
                )
                .returning(RuntimeCommand.id)
            )
            if changed is None:
                raise RuntimeIdentityError("command state changed concurrently")
            next_value = await db.scalar(
                update(Conversation)
                .where(Conversation.id == command.conversation_id)
                .values(next_stream_seq=Conversation.next_stream_seq + 1)
                .returning(Conversation.next_stream_seq)
            )
            assert next_value is not None
            db.add(ConversationChange(
                conversation_id=command.conversation_id,
                stream_seq=int(next_value) - 1,
                change_type="command.update",
                payload={
                    "command_id": command_id,
                    "client_msg_id": command.client_msg_id,
                    "state": target.value,
                    "error": error,
                    "runtime_epoch": command.runtime_epoch,
                    "ingest_mode": IngestMode.LIVE.value,
                },
            ))
            await db.commit()
            command = await db.get(RuntimeCommand, command_id)
            assert command is not None
            return command

    @_serialized_write
    async def create_interaction(
        self,
        *,
        conversation_id: str,
        binding_id: str,
        runtime_epoch: int,
        external_request_id: str,
        kind: str,
        payload: dict[str, Any],
    ) -> RuntimeInteraction:
        async with self._sm() as db:
            await self._binding(
                db,
                binding_id=binding_id,
                runtime_epoch=runtime_epoch,
                conversation_id=conversation_id,
            )
            interaction_id = str(uuid.uuid4())
            inserted = await db.scalar(
                sqlite_insert(RuntimeInteraction)
                .values(
                    id=interaction_id,
                    conversation_id=conversation_id,
                    binding_id=binding_id,
                    runtime_epoch=runtime_epoch,
                    external_request_id=external_request_id,
                    revision=1,
                    kind=kind,
                    state=InteractionState.PENDING.value,
                    payload=dict(payload),
                    created_at=now_utc_naive(),
                )
                .on_conflict_do_nothing(
                    index_elements=["binding_id", "external_request_id"]
                )
                .returning(RuntimeInteraction.id)
            )
            if inserted is None:
                existing = await db.scalar(select(RuntimeInteraction).where(
                    RuntimeInteraction.binding_id == binding_id,
                    RuntimeInteraction.external_request_id == external_request_id,
                ))
                if existing is None or existing.payload != payload or existing.kind != kind:
                    raise IdempotencyConflict("interaction request id was reused")
                await db.commit()
                return existing
            next_value = await db.scalar(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(next_stream_seq=Conversation.next_stream_seq + 1)
                .returning(Conversation.next_stream_seq)
            )
            assert next_value is not None
            db.add(ConversationChange(
                conversation_id=conversation_id,
                stream_seq=int(next_value) - 1,
                change_type="interaction.created",
                payload={
                    "interaction_id": interaction_id,
                    "binding_id": binding_id,
                    "runtime_epoch": runtime_epoch,
                    "revision": 1,
                    "kind": kind,
                    "state": InteractionState.PENDING.value,
                    "payload": dict(payload),
                },
            ))
            await db.commit()
            interaction = await db.get(RuntimeInteraction, interaction_id)
            assert interaction is not None
            return interaction

    @_serialized_write
    async def answer_interaction(
        self,
        interaction_id: str,
        *,
        binding_id: str,
        runtime_epoch: int,
        revision: int,
        response: dict[str, Any],
        state: InteractionState = InteractionState.ANSWERED,
    ) -> RuntimeInteraction:
        if state not in {InteractionState.ANSWERED, InteractionState.DECLINED}:
            raise ValueError("an answer must resolve or decline the interaction")
        async with self._sm() as db:
            try:
                await self._binding(
                    db, binding_id=binding_id, runtime_epoch=runtime_epoch
                )
            except RuntimeIdentityError as exc:
                raise StaleInteraction(str(exc)) from exc
            changed = await db.scalar(
                update(RuntimeInteraction)
                .where(
                    RuntimeInteraction.id == interaction_id,
                    RuntimeInteraction.binding_id == binding_id,
                    RuntimeInteraction.runtime_epoch == runtime_epoch,
                    RuntimeInteraction.revision == revision,
                    RuntimeInteraction.state == InteractionState.PENDING.value,
                )
                .values(
                    state=state.value,
                    response=dict(response),
                    revision=RuntimeInteraction.revision + 1,
                    resolved_at=now_utc_naive(),
                )
                .returning(RuntimeInteraction.id)
            )
            if changed is None:
                await db.rollback()
                raise StaleInteraction(
                    "interaction changed or belongs to another runtime epoch"
                )
            interaction = await db.get(RuntimeInteraction, interaction_id)
            assert interaction is not None
            next_value = await db.scalar(
                update(Conversation)
                .where(Conversation.id == interaction.conversation_id)
                .values(next_stream_seq=Conversation.next_stream_seq + 1)
                .returning(Conversation.next_stream_seq)
            )
            assert next_value is not None
            db.add(ConversationChange(
                conversation_id=interaction.conversation_id,
                stream_seq=int(next_value) - 1,
                change_type="interaction.update",
                payload={
                    "interaction_id": interaction_id,
                    "binding_id": binding_id,
                    "runtime_epoch": runtime_epoch,
                    "revision": interaction.revision,
                    "state": state.value,
                    "response": dict(response),
                },
            ))
            await db.commit()
            return interaction

    @_serialized_write
    async def expire_interaction(
        self,
        interaction_id: str,
        *,
        binding_id: str,
        runtime_epoch: int,
    ) -> None:
        """Clear a pending UI request when its ACP process cannot answer."""
        async with self._sm() as db:
            changed = (await db.execute(
                update(RuntimeInteraction)
                .where(
                    RuntimeInteraction.id == interaction_id,
                    RuntimeInteraction.binding_id == binding_id,
                    RuntimeInteraction.runtime_epoch == runtime_epoch,
                    RuntimeInteraction.state == InteractionState.PENDING.value,
                )
                .values(
                    state=InteractionState.EXPIRED.value,
                    revision=RuntimeInteraction.revision + 1,
                    resolved_at=now_utc_naive(),
                )
                .returning(
                    RuntimeInteraction.conversation_id,
                    RuntimeInteraction.revision,
                )
            )).first()
            if changed is not None:
                next_value = await db.scalar(
                    update(Conversation)
                    .where(Conversation.id == changed.conversation_id)
                    .values(next_stream_seq=Conversation.next_stream_seq + 1)
                    .returning(Conversation.next_stream_seq)
                )
                assert next_value is not None
                db.add(ConversationChange(
                    conversation_id=changed.conversation_id,
                    stream_seq=int(next_value) - 1,
                    change_type="interaction.update",
                    payload={
                        "interaction_id": interaction_id,
                        "binding_id": binding_id,
                        "runtime_epoch": runtime_epoch,
                        "revision": changed.revision,
                        "state": InteractionState.EXPIRED.value,
                    },
                ))
            await db.commit()

    async def changes_after(
        self, conversation_id: str, *, after: int, limit: int = 500
    ) -> list[ConversationChange]:
        if limit < 1 or limit > 2000:
            raise ValueError("limit must be between 1 and 2000")
        async with self._sm() as db:
            return list((await db.scalars(
                select(ConversationChange)
                .where(
                    ConversationChange.conversation_id == conversation_id,
                    ConversationChange.stream_seq > after,
                )
                .order_by(ConversationChange.stream_seq)
                .limit(limit)
            )).all())

    async def history_page(
        self,
        conversation_id: str,
        *,
        before_ordinal: int | None = None,
        limit: int = 100,
    ) -> HistoryPage:
        """Read an older-first page; replay changes after stream_seq to catch up."""
        if limit < 1 or limit > 500:
            raise ValueError("limit must be between 1 and 500")
        if before_ordinal is not None and before_ordinal < 1:
            raise ValueError("before_ordinal must be positive")
        async with self._sm() as db:
            conversation = await db.get(Conversation, conversation_id)
            if conversation is None:
                raise RuntimeIdentityError("conversation does not exist")
            stream_seq = conversation.next_stream_seq - 1
            query = select(ConversationItem).where(
                ConversationItem.conversation_id == conversation_id,
                ConversationItem.deleted_at.is_(None),
            )
            if before_ordinal is not None:
                query = query.where(ConversationItem.ordinal < before_ordinal)
            rows = (await db.scalars(
                query.order_by(ConversationItem.ordinal.desc()).limit(limit + 1)
            )).all()
            selected = rows[:limit]
            item_rows = tuple(reversed(selected))
            turn_ids = list(dict.fromkeys(
                item.turn_id for item in item_rows if item.turn_id
            ))
            turn_rows = (await db.scalars(
                select(ConversationTurn).where(ConversationTurn.id.in_(turn_ids))
            )).all() if turn_ids else ()
            turns_by_id = {turn.id: turn for turn in turn_rows}
            turns = tuple(turns_by_id[turn_id] for turn_id in turn_ids)
            return HistoryPage(
                stream_seq=stream_seq,
                items=item_rows,
                turns=turns,
                next_before_ordinal=(
                    selected[-1].ordinal if len(rows) > limit else None
                ),
                session_usage=(
                    dict(conversation.session_usage)
                    if conversation.session_usage is not None else None
                ),
            )

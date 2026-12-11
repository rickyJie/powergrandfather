from __future__ import annotations

import pytest
from csm.models import (
    Base,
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
from csm.models.session import SessionStatus, SessionType
from csm.runtime.contracts import (
    CommandState,
    IngestMode,
    ItemMutation,
    ItemOperation,
    ItemPhase,
    SourceIdentity,
    TurnState,
)
from csm.runtime.store import (
    ConversationStore,
    IdempotencyConflict,
    RuntimeIdentityError,
    StaleInteraction,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def _database():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as db:
        conversation = Conversation()
        session = Session(
            cwd="/tmp",
            agent="opencode",
            type=SessionType.INTERACTIVE,
            status=SessionStatus.RUNNING,
        )
        db.add_all([conversation, session])
        await db.flush()
        binding = RuntimeBinding(
            conversation_id=conversation.id,
            session_id=session.id,
            runtime_epoch=1,
            profile_id="acp-v1",
            control_kind="acp",
            event_kind="acp",
            command_snapshot=["opencode", "acp"],
            feature_snapshot=["structured_messages"],
        )
        db.add(binding)
        await db.commit()
        return engine, sm, conversation.id, binding.id


async def test_item_ingress_deduplicates_source_and_revision() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)

    result = await store.apply_item(
        SourceIdentity(binding_id, 1, "frame-1", IngestMode.LIVE),
        ItemMutation(
            conversation_id=conversation_id,
            item_id="item-1",
            turn_id=None,
            revision=1,
            operation=ItemOperation.UPSERT,
            phase=ItemPhase.STREAMING,
            kind="message",
            role="assistant",
            content={"text": "hel"},
        ),
    )
    assert (result.status, result.stream_seq) == ("applied", 1)

    duplicate = await store.apply_item(
        SourceIdentity(binding_id, 1, "frame-1", IngestMode.LIVE),
        ItemMutation(
            conversation_id=conversation_id,
            item_id="item-1",
            turn_id=None,
            revision=2,
            operation=ItemOperation.UPSERT,
            phase=ItemPhase.COMPLETE,
            kind="message",
            role="assistant",
            content={"text": "must not replace"},
        ),
    )
    assert duplicate.status == "duplicate"

    stale = await store.apply_item(
        SourceIdentity(binding_id, 1, "frame-2", IngestMode.LIVE),
        ItemMutation(
            conversation_id=conversation_id,
            item_id="item-1",
            turn_id=None,
            revision=1,
            operation=ItemOperation.UPSERT,
            phase=ItemPhase.COMPLETE,
            kind="message",
            role="assistant",
            content={"text": "also stale"},
        ),
    )
    assert stale.status == "stale"

    final = await store.apply_item(
        SourceIdentity(binding_id, 1, "frame-3", IngestMode.LIVE),
        ItemMutation(
            conversation_id=conversation_id,
            item_id="item-1",
            turn_id=None,
            revision=2,
            operation=ItemOperation.UPSERT,
            phase=ItemPhase.COMPLETE,
            kind="message",
            role="assistant",
            content={"text": "hello"},
        ),
    )
    assert (final.status, final.stream_seq) == ("applied", 2)
    assert [change.stream_seq for change in await store.changes_after(
        conversation_id, after=0
    )] == [1, 2]

    async with sm() as db:
        item = await db.get(ConversationItem, "item-1")
        receipts = list((await db.scalars(select(SourceUpdateReceipt))).all())
        assert item is not None and item.content == {"text": "hello"}
        assert sorted(receipt.result for receipt in receipts) == [
            "applied", "applied", "stale"
        ]
    await engine.dispose()


async def test_history_page_and_change_cursor_cover_live_completion() -> None:
    engine, _sm, conversation_id, binding_id = await _database()
    store = ConversationStore(_sm)
    await store.ensure_turn(
        turn_id="turn-1",
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        historical=False,
    )
    for index in range(1, 4):
        await store.apply_item(
            SourceIdentity(binding_id, 1, f"frame-{index}", IngestMode.LIVE),
            ItemMutation(
                conversation_id=conversation_id,
                item_id=f"item-{index}",
                turn_id="turn-1",
                revision=1,
                operation=ItemOperation.UPSERT,
                phase=ItemPhase.COMPLETE,
                kind="message",
                role="assistant",
                content={"text": str(index)},
            ),
        )
    await store.finish_turn(
        "turn-1", TurnState.COMPLETED,
        binding_id=binding_id, runtime_epoch=1,
        turn_usage={"total_tokens": 3},
    )
    latest = await store.history_page(conversation_id, limit=2)
    assert [item.id for item in latest.items] == ["item-2", "item-3"]
    assert latest.next_before_ordinal == 2
    assert latest.turns[0].state == "completed"
    assert latest.turns[0].turn_usage == {"total_tokens": 3}
    prior_changes = await store.changes_after(conversation_id, after=0)
    assert prior_changes[0].change_type == "turn.created"
    assert prior_changes[-1].change_type == "turn.update"
    assert prior_changes[-1].payload["turn_usage"] == {"total_tokens": 3}
    older = await store.history_page(
        conversation_id, before_ordinal=latest.next_before_ordinal, limit=2
    )
    assert [item.id for item in older.items] == ["item-1"]
    assert older.next_before_ordinal is None

    await store.ensure_turn(
        turn_id="turn-2",
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        historical=False,
    )
    changes = await store.changes_after(conversation_id, after=latest.stream_seq)
    assert [(change.change_type, change.turn_id) for change in changes] == [
        ("turn.created", "turn-2")
    ]
    await store.apply_item(
        SourceIdentity(binding_id, 1, "frame-4", IngestMode.LIVE),
        ItemMutation(
            conversation_id=conversation_id,
            item_id="item-4",
            turn_id="turn-2",
            revision=1,
            operation=ItemOperation.UPSERT,
            phase=ItemPhase.COMPLETE,
            kind="message",
            role="assistant",
            content={"text": "4"},
        ),
    )
    page = await store.history_page(conversation_id, limit=4)
    assert [turn.id for turn in page.turns] == ["turn-1", "turn-2"]
    await engine.dispose()


async def test_item_ingress_rejects_stale_epoch() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    with pytest.raises(RuntimeIdentityError, match="stale runtime epoch"):
        await store.apply_item(
            SourceIdentity(binding_id, 2, "late-frame", IngestMode.LIVE),
            ItemMutation(
                conversation_id=conversation_id,
                item_id="item",
                turn_id=None,
                revision=1,
                operation=ItemOperation.UPSERT,
                phase=ItemPhase.COMPLETE,
                kind="message",
                content={"text": "late"},
            ),
        )
    await engine.dispose()


async def test_live_turn_cannot_reuse_id_from_previous_binding() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    await store.ensure_turn(
        turn_id="old-turn",
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        historical=False,
    )
    async with sm() as db:
        session = Session(
            cwd="/tmp",
            agent="opencode",
            type=SessionType.INTERACTIVE,
            status=SessionStatus.RUNNING,
        )
        db.add(session)
        await db.flush()
        next_binding = RuntimeBinding(
            conversation_id=conversation_id,
            session_id=session.id,
            runtime_epoch=2,
            profile_id="acp-v1",
            control_kind="acp",
            event_kind="acp",
            command_snapshot=["opencode", "acp"],
            feature_snapshot=["structured_messages"],
        )
        db.add(next_binding)
        await db.commit()
    with pytest.raises(RuntimeIdentityError, match="live turn belongs"):
        await store.ensure_turn(
            turn_id="old-turn",
            conversation_id=conversation_id,
            binding_id=next_binding.id,
            runtime_epoch=2,
            historical=False,
        )
    await engine.dispose()


async def test_older_binding_cannot_write_after_conversation_resumes() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    async with sm() as db:
        session = Session(
            cwd="/tmp",
            agent="opencode",
            type=SessionType.INTERACTIVE,
            status=SessionStatus.RUNNING,
        )
        db.add(session)
        await db.flush()
        db.add(RuntimeBinding(
            conversation_id=conversation_id,
            session_id=session.id,
            runtime_epoch=2,
            profile_id="acp-v1",
            control_kind="acp",
            event_kind="acp",
            command_snapshot=["opencode", "acp"],
            feature_snapshot=["structured_messages"],
        ))
        await db.commit()

    with pytest.raises(RuntimeIdentityError, match="stale runtime binding"):
        await ConversationStore(sm).apply_item(
            SourceIdentity(binding_id, 1, "late-frame", IngestMode.LIVE),
            ItemMutation(
                conversation_id=conversation_id,
                item_id="old-process-item",
                turn_id=None,
                revision=1,
                operation=ItemOperation.UPSERT,
                phase=ItemPhase.COMPLETE,
                kind="message",
                content={"text": "late"},
            ),
        )
    await engine.dispose()


async def test_new_binding_reconciles_unfinished_old_runtime_rows() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    accepted = await store.accept_command(
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        client_msg_id="not-sent",
        kind="prompt",
        payload={"text": "a"},
    )
    dispatched = await store.accept_command(
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        client_msg_id="sent",
        kind="prompt",
        payload={"text": "b"},
    )
    await store.transition_command(
        dispatched.command.id,
        expected=CommandState.ACCEPTED,
        target=CommandState.DISPATCHING,
    )
    await store.transition_command(
        dispatched.command.id,
        expected=CommandState.DISPATCHING,
        target=CommandState.DISPATCHED,
    )
    interaction = await store.create_interaction(
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_request_id="permission-1",
        kind="session/request_permission",
        payload={"tool": "write"},
    )
    assert [row.id for row in await store.pending_interactions(conversation_id)] == [
        interaction.id
    ]
    async with sm() as db:
        binding = await db.get(RuntimeBinding, binding_id)
        assert binding is not None
        session = await db.get(Session, binding.session_id)
        assert session is not None
        session.status = SessionStatus.CRASHED
        await db.commit()
    assert await store.pending_interactions(conversation_id) == []
    async with sm() as db:
        session = await db.get(Session, binding.session_id)
        assert session is not None
        session.status = SessionStatus.RUNNING
        await db.commit()
    await store.ensure_turn(
        turn_id="old-turn",
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        historical=False,
    )
    await store.apply_item(
        SourceIdentity(binding_id, 1, "old-stream", IngestMode.LIVE),
        ItemMutation(
            conversation_id=conversation_id,
            item_id="old-streaming-item",
            turn_id="old-turn",
            revision=1,
            operation=ItemOperation.UPSERT,
            phase=ItemPhase.STREAMING,
            kind="message",
            role="assistant",
            content={"text": "partial"},
        ),
    )
    async with sm() as db:
        session = Session(
            cwd="/tmp",
            agent="opencode",
            type=SessionType.INTERACTIVE,
            status=SessionStatus.RUNNING,
        )
        db.add(session)
        await db.flush()
        binding = RuntimeBinding(
            conversation_id=conversation_id,
            session_id=session.id,
            runtime_epoch=2,
            profile_id="acp-v1",
            control_kind="acp",
            event_kind="acp",
            command_snapshot=["opencode", "acp"],
            feature_snapshot=["structured_messages"],
        )
        db.add(binding)
        await db.commit()
        new_binding_id = binding.id

    assert await store.pending_interactions(conversation_id) == []

    await store.reconcile_previous_runtime(
        conversation_id=conversation_id,
        binding_id=new_binding_id,
        runtime_epoch=2,
    )
    recovery_changes = await store.changes_after(conversation_id, after=0)
    await store.reconcile_previous_runtime(
        conversation_id=conversation_id,
        binding_id=new_binding_id,
        runtime_epoch=2,
    )
    assert sorted(
        change.payload["state"] for change in recovery_changes
        if change.change_type == "command.update"
        and change.payload["ingest_mode"] == "historical"
    ) == ["ambiguous", "failed"]
    assert all(
        change.payload["error"] and change.payload["runtime_epoch"] == 1
        for change in recovery_changes
        if change.change_type == "command.update"
        and change.payload["ingest_mode"] == "historical"
    )
    assert [
        change.payload["state"] for change in recovery_changes
        if change.change_type == "interaction.update"
    ] == ["expired"]
    assert [
        change.payload["state"] for change in recovery_changes
        if change.change_type == "turn.update"
    ] == ["interrupted"]
    assert len(recovery_changes) == len(await store.changes_after(
        conversation_id, after=0
    ))
    async with sm() as db:
        not_sent = await db.get(RuntimeCommand, accepted.command.id)
        sent = await db.get(RuntimeCommand, dispatched.command.id)
        pending = await db.get(RuntimeInteraction, interaction.id)
        turn = await db.get(ConversationTurn, "old-turn")
        item = await db.get(ConversationItem, "old-streaming-item")
        changes = list((await db.scalars(select(ConversationChange).where(
            ConversationChange.item_id == "old-streaming-item"
        ))).all())
        assert not_sent is not None and not_sent.state == "failed"
        assert sent is not None and sent.state == "ambiguous"
        assert pending is not None and pending.state == "expired"
        assert pending.revision == 2
        assert turn is not None and turn.state == "interrupted"
        assert item is not None and item.phase == "interrupted" and item.revision == 2
        assert len(changes) == 2
        assert changes[-1].payload["ingest_mode"] == "historical"
    await engine.dispose()


async def test_command_is_durable_and_idempotent() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    first = await store.accept_command(
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        client_msg_id="client-1",
        kind="prompt",
        payload={"text": "hello"},
    )
    retry = await store.accept_command(
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        client_msg_id="client-1",
        kind="prompt",
        payload={"text": "hello"},
    )
    assert retry.deduplicated is True
    assert retry.command.id == first.command.id
    changes = await store.changes_after(conversation_id, after=0)
    assert [(change.change_type, change.payload["state"]) for change in changes] == [
        ("command.created", "accepted"),
    ]
    assert changes[0].payload["command_id"] == first.command.id
    assert changes[0].payload["client_msg_id"] == "client-1"
    assert changes[0].payload["payload"] == {"text": "hello"}

    with pytest.raises(IdempotencyConflict):
        await store.accept_command(
            conversation_id=conversation_id,
            binding_id=binding_id,
            runtime_epoch=1,
            client_msg_id="client-1",
            kind="prompt",
            payload={"text": "different"},
        )

    dispatching = await store.transition_command(
        first.command.id,
        expected=CommandState.ACCEPTED,
        target=CommandState.DISPATCHING,
    )
    assert dispatching.state == "dispatching"
    reconnect_receipts = await store.recent_commands(conversation_id)
    assert [(command.id, command.client_msg_id, command.state)
            for command in reconnect_receipts] == [
        (first.command.id, "client-1", "dispatching"),
    ]
    changes = await store.changes_after(conversation_id, after=0)
    assert [(change.stream_seq, change.change_type, change.payload["state"])
            for change in changes] == [
        (1, "command.created", "accepted"),
        (2, "command.update", "dispatching"),
    ]
    with pytest.raises(RuntimeIdentityError, match="concurrently"):
        await store.transition_command(
            first.command.id,
            expected=CommandState.ACCEPTED,
            target=CommandState.FAILED,
        )
    assert len(await store.recent_commands(conversation_id)) == 1
    with pytest.raises(ValueError, match="limit"):
        await store.recent_commands(conversation_id, limit=0)
    await engine.dispose()


async def test_interaction_answer_cas_rejects_old_runtime() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    interaction = await store.create_interaction(
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_request_id="permission-7",
        kind="permission",
        payload={"tool": "write"},
    )

    with pytest.raises(StaleInteraction):
        await store.answer_interaction(
            interaction.id,
            binding_id=binding_id,
            runtime_epoch=2,
            revision=1,
            response={"option": "allow"},
        )

    answered = await store.answer_interaction(
        interaction.id,
        binding_id=binding_id,
        runtime_epoch=1,
        revision=1,
        response={"option": "allow"},
    )
    assert answered.state == "answered"
    assert answered.revision == 2
    changes = await store.changes_after(conversation_id, after=0)
    assert [change.change_type for change in changes] == [
        "interaction.created", "interaction.update"
    ]
    assert changes[0].payload["interaction_id"] == interaction.id
    assert changes[1].payload["revision"] == 2
    assert changes[1].payload["state"] == "answered"
    with pytest.raises(StaleInteraction):
        await store.answer_interaction(
            interaction.id,
            binding_id=binding_id,
            runtime_epoch=1,
            revision=1,
            response={"option": "allow"},
        )
    assert len(await store.changes_after(conversation_id, after=0)) == 2
    await engine.dispose()


async def test_expired_interaction_emits_one_catchup_change() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    interaction = await store.create_interaction(
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_request_id="permission-expire",
        kind="session/request_permission",
        payload={"options": []},
    )
    await store.expire_interaction(
        interaction.id, binding_id=binding_id, runtime_epoch=1
    )
    await store.expire_interaction(
        interaction.id, binding_id=binding_id, runtime_epoch=1
    )
    changes = await store.changes_after(conversation_id, after=0)
    assert [change.change_type for change in changes] == [
        "interaction.created", "interaction.update"
    ]
    assert changes[-1].payload["state"] == "expired"
    assert changes[-1].payload["revision"] == 2
    await engine.dispose()

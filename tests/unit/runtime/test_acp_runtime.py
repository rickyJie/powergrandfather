from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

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
)
from csm.models.session import SessionStatus, SessionType
from csm.runtime.acp_client import AcpProcessExited, AcpRemoteError
from csm.runtime.acp_interactions import AcpInteractionBroker
from csm.runtime.acp_runtime import AcpConversationRuntime
from csm.runtime.store import ConversationStore
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

FIXTURE = Path(__file__).parents[2] / "fixtures" / "fake_acp_agent.py"


async def _database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'csm.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as db:
        conversation = Conversation()
        session = Session(
            cwd=str(FIXTURE.parent),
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
            command_snapshot=[sys.executable, str(FIXTURE)],
            feature_snapshot=["structured_messages", "history"],
        )
        db.add(binding)
        await db.commit()
        return engine, sm, conversation.id, binding.id


async def _second_binding(sm, conversation_id: str) -> str:
    async with sm() as db:
        session = Session(
            cwd=str(FIXTURE.parent),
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
            command_snapshot=[sys.executable, str(FIXTURE)],
            feature_snapshot=["structured_messages", "history"],
        )
        db.add(binding)
        await db.commit()
        return binding.id


async def test_startup_permission_can_be_answered_before_session_new_returns(tmp_path) -> None:
    engine, sm, conversation_id, binding_id = await _database(tmp_path)
    broker: AcpInteractionBroker | None = None
    pending_interaction: RuntimeInteraction | None = None
    pending = asyncio.Event()

    async def on_ready(value: AcpInteractionBroker) -> None:
        nonlocal broker
        broker = value

    async def on_pending(value: RuntimeInteraction) -> None:
        nonlocal pending_interaction
        pending_interaction = value
        pending.set()

    opening = asyncio.create_task(AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        env={**os.environ, "FAKE_ACP_STARTUP_PERMISSION": "1"},
        on_interactions_ready=on_ready,
        on_pending_interaction=on_pending,
        timeout=1,
    ))
    runtime: AcpConversationRuntime | None = None
    try:
        await asyncio.wait_for(pending.wait(), 1)
        assert broker is not None and pending_interaction is not None
        assert not opening.done()
        await broker.answer(
            pending_interaction.id,
            revision=1,
            response={"outcome": {"outcome": "selected", "optionId": "allow-once"}},
        )
        runtime = await asyncio.wait_for(opening, 1)
        assert runtime.session_id == "fake-session"
    finally:
        if runtime is not None:
            await runtime.close()
        else:
            opening.cancel()
            await asyncio.gather(opening, return_exceptions=True)
        await engine.dispose()


async def test_startup_timeout_expires_unanswered_permission(tmp_path) -> None:
    engine, sm, conversation_id, binding_id = await _database(tmp_path)
    pending = asyncio.Event()

    async def on_pending(_value: RuntimeInteraction) -> None:
        pending.set()

    opening = asyncio.create_task(AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        env={**os.environ, "FAKE_ACP_STARTUP_PERMISSION": "1"},
        on_pending_interaction=on_pending,
        timeout=1,
    ))
    try:
        await asyncio.wait_for(pending.wait(), 1)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(opening, 3)
        async with sm() as db:
            interactions = list((await db.scalars(select(RuntimeInteraction))).all())
            assert len(interactions) == 1
            assert interactions[0].state == "expired"
    finally:
        if not opening.done():
            opening.cancel()
            await asyncio.gather(opening, return_exceptions=True)
        await engine.dispose()


async def test_prompt_persists_turn_command_and_streamed_reply(tmp_path) -> None:
    engine, sm, conversation_id, binding_id = await _database(tmp_path)
    runtime: AcpConversationRuntime | None = None

    async def approve(interaction) -> None:
        assert runtime is not None
        await runtime.interactions.answer(
            interaction.id,
            revision=1,
            response={"outcome": {"outcome": "selected", "optionId": "allow-once"}},
        )

    runtime = await AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        env={
            **os.environ,
            "FAKE_ACP_TURN_USAGE": "1",
            "FAKE_ACP_LIVE_USAGE_UPDATE": "1",
        },
        on_pending_interaction=approve,
        timeout=1,
    )
    try:
        result = await asyncio.wait_for(
            runtime.prompt("hi", client_msg_id="client-1"), 3
        )
        assert result["stop_reason"] == "end_turn"
        assert result["turn_usage"] == {
            "total_tokens": 15,
            "input_tokens": 10,
            "output_tokens": 5,
            "thought_tokens": 2,
            "cached_read_tokens": None,
            "cached_write_tokens": None,
        }
        retry = await asyncio.wait_for(
            runtime.prompt("hi", client_msg_id="client-1"), 3
        )
        assert retry["deduplicated"] is True
        assert retry["command_id"] == result["command_id"]

        async with sm() as db:
            command = await db.get(RuntimeCommand, result["command_id"])
            turn = await db.get(ConversationTurn, result["turn_id"])
            items = list((await db.scalars(select(ConversationItem).order_by(
                ConversationItem.ordinal
            ))).all())
            assert command is not None and command.state == "observed"
            assert turn is not None and turn.state == "completed"
            assert turn.turn_usage == result["turn_usage"]
            assert turn.raw_usage == result["usage"]
            conversation = await db.get(Conversation, conversation_id)
            assert conversation is not None
            assert conversation.session_usage == {
                "context_used": 20,
                "context_size": 200,
                "cumulative_cost_amount": None,
                "cumulative_cost_currency": None,
            }
            changes = list((await db.scalars(select(ConversationChange))).all())
            assert len([change for change in changes if change.change_type == "usage.update"]) == 1
            assert [(item.role, item.content["text"]) for item in items] == [
                ("user", "hi"),
                ("assistant", "hello world"),
            ]
    finally:
        await runtime.close()
        await engine.dispose()


async def test_cancel_waits_for_agent_stop_reason_and_cancels_permission(tmp_path) -> None:
    engine, sm, conversation_id, binding_id = await _database(tmp_path)
    pending = asyncio.Event()

    async def on_pending(_interaction) -> None:
        pending.set()

    runtime = await AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        on_pending_interaction=on_pending,
        timeout=1,
    )
    try:
        prompt = asyncio.create_task(runtime.prompt("wait", client_msg_id="client-2"))
        await asyncio.wait_for(pending.wait(), 1)
        await runtime.cancel()
        result = await asyncio.wait_for(prompt, 1)
        assert result["stop_reason"] == "cancelled"
        async with sm() as db:
            turn = await db.get(ConversationTurn, result["turn_id"])
            assert turn is not None and turn.state == "cancelled"
    finally:
        await runtime.close()
        async with sm() as db:
            interactions = list((await db.scalars(select(RuntimeInteraction))).all())
            assert len(interactions) == 1
            assert interactions[0].state == "declined"
            assert interactions[0].response == {"outcome": {"outcome": "cancelled"}}
        await engine.dispose()


async def test_local_prompt_task_cancellation_reaps_runtime(tmp_path) -> None:
    engine, sm, conversation_id, binding_id = await _database(tmp_path)
    pending = asyncio.Event()

    async def on_pending(_interaction) -> None:
        pending.set()

    runtime = await AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        on_pending_interaction=on_pending,
        timeout=1,
    )
    try:
        prompt = asyncio.create_task(runtime.prompt("wait", client_msg_id="local-cancel"))
        await asyncio.wait_for(pending.wait(), 1)
        prompt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(prompt, 5)
        assert runtime.session.client.returncode is not None
        with pytest.raises(AcpProcessExited, match="runtime is closed"):
            await runtime.prompt("next", client_msg_id="after-local-cancel")
        async with sm() as db:
            command = await db.scalar(select(RuntimeCommand).where(
                RuntimeCommand.client_msg_id == "local-cancel"
            ))
            turn = await db.scalar(select(ConversationTurn))
            assert command is not None and command.state == "ambiguous"
            assert turn is not None and turn.state == "interrupted"
    finally:
        await runtime.close()
        await engine.dispose()


async def test_remote_prompt_error_marks_command_and_turn_failed(tmp_path) -> None:
    engine, sm, conversation_id, binding_id = await _database(tmp_path)
    runtime = await AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        env={**os.environ, "FAKE_ACP_PROMPT_ERROR": "1"},
        timeout=1,
    )
    try:
        with pytest.raises(AcpRemoteError, match="fake prompt failed"):
            await asyncio.wait_for(runtime.prompt("hi", client_msg_id="failed-1"), 2)
        async with sm() as db:
            command = await db.scalar(select(RuntimeCommand).where(
                RuntimeCommand.client_msg_id == "failed-1"
            ))
            turn = await db.scalar(select(ConversationTurn))
            assert command is not None and command.state == "failed"
            assert turn is not None and turn.state == "failed"
    finally:
        await runtime.close()
        await engine.dispose()


async def test_prompt_error_resolves_in_flight_permission(tmp_path) -> None:
    engine, sm, conversation_id, binding_id = await _database(tmp_path)
    runtime = await AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        env={**os.environ, "FAKE_ACP_FAIL_AFTER_PERMISSION": "1"},
        timeout=1,
    )
    try:
        with pytest.raises(AcpRemoteError, match="fake failure after permission"):
            await asyncio.wait_for(runtime.prompt("hi", client_msg_id="failed-after-perm"), 2)
        async with sm() as db:
            interaction = await db.scalar(select(RuntimeInteraction))
            assert interaction is not None and interaction.state == "declined"
            assert interaction.response == {"outcome": {"outcome": "cancelled"}}
            turn = await db.scalar(select(ConversationTurn))
            assert turn is not None and turn.state == "failed"
    finally:
        await runtime.close()
        await engine.dispose()


async def test_agent_cancelled_prompt_resolves_in_flight_permission(tmp_path) -> None:
    engine, sm, conversation_id, binding_id = await _database(tmp_path)
    runtime = await AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        env={**os.environ, "FAKE_ACP_AUTO_CANCEL": "1"},
        timeout=1,
    )
    try:
        result = await asyncio.wait_for(
            runtime.prompt("cancel", client_msg_id="cancelled-by-agent"), 2
        )
        assert result["stop_reason"] == "cancelled"
        async with sm() as db:
            interactions = list((await db.scalars(select(RuntimeInteraction))).all())
            assert len(interactions) == 1
            assert interactions[0].state == "declined"
            assert interactions[0].response == {"outcome": {"outcome": "cancelled"}}
    finally:
        await runtime.close()
        await engine.dispose()


async def test_completed_prompt_resolves_orphaned_permission(tmp_path) -> None:
    engine, sm, conversation_id, binding_id = await _database(tmp_path)
    runtime = await AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        env={**os.environ, "FAKE_ACP_AUTO_END": "1"},
        timeout=1,
    )
    try:
        result = await asyncio.wait_for(
            runtime.prompt("done", client_msg_id="end-with-orphan"), 2
        )
        assert result["stop_reason"] == "end_turn"
        async with sm() as db:
            interactions = list((await db.scalars(select(RuntimeInteraction))).all())
            assert len(interactions) == 1
            assert interactions[0].state == "declined"
            assert interactions[0].response == {"outcome": {"outcome": "cancelled"}}
    finally:
        await runtime.close()
        await engine.dispose()


async def test_historical_usage_cannot_replace_newer_context_snapshot(tmp_path) -> None:
    engine, sm, conversation_id, binding_id = await _database(tmp_path)
    store = ConversationStore(sm)
    newer_usage = {
        "context_used": 20,
        "context_size": 200,
        "cumulative_cost_amount": None,
        "cumulative_cost_currency": None,
    }
    await store.set_session_usage(
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        usage=newer_usage,
    )
    second_id = await _second_binding(sm, conversation_id)
    runtime = await AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=store,
        conversation_id=conversation_id,
        binding_id=second_id,
        runtime_epoch=2,
        external_session_id="fake-session",
        env={**os.environ, "FAKE_ACP_LOAD_USAGE_UPDATE": "1"},
        timeout=1,
    )
    try:
        assert runtime.session_usage == newer_usage
        async with sm() as db:
            conversation = await db.get(Conversation, conversation_id)
            assert conversation is not None and conversation.session_usage == newer_usage
            changes = list((await db.scalars(select(ConversationChange))).all())
            assert len([change for change in changes if change.change_type == "usage.update"]) == 1
    finally:
        await runtime.close()
        await engine.dispose()


async def test_load_replay_then_prompt_keeps_one_history(tmp_path) -> None:
    engine, sm, conversation_id, binding_id = await _database(tmp_path)
    current: AcpConversationRuntime | None = None
    metadata_modes: list[tuple[str, str]] = []

    async def approve(interaction) -> None:
        assert current is not None
        await current.interactions.answer(
            interaction.id,
            revision=1,
            response={"outcome": {"outcome": "selected", "optionId": "allow-once"}},
        )

    async def on_metadata(method, params, mode) -> None:
        if method == "session/update":
            metadata_modes.append((params["update"]["sessionUpdate"], mode.value))

    current = await AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        on_pending_interaction=approve,
        timeout=1,
    )
    try:
        await asyncio.wait_for(current.prompt("hi", client_msg_id="before-restart"), 2)
    finally:
        await current.close()

    resumed_id = await _second_binding(sm, conversation_id)
    current = await AcpConversationRuntime.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        store=ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=resumed_id,
        runtime_epoch=2,
        external_session_id="fake-session",
        env={
            **os.environ,
            "FAKE_ACP_LOAD_FULL_REPLAY": "1",
            "FAKE_ACP_LOAD_USAGE_UPDATE": "1",
        },
        on_metadata=on_metadata,
        on_pending_interaction=approve,
        timeout=1,
    )
    try:
        async with sm() as db:
            assert len(list((await db.scalars(select(ConversationItem))).all())) == 2
        assert current.session_usage == {
            "context_used": 12,
            "context_size": 200,
            "cumulative_cost_amount": None,
            "cumulative_cost_currency": None,
        }
        async with sm() as db:
            conversation = await db.get(Conversation, conversation_id)
            assert conversation is not None and conversation.session_usage is None
            changes = list((await db.scalars(select(ConversationChange))).all())
            assert not any(change.change_type == "usage.update" for change in changes)
        await asyncio.wait_for(current.prompt("next", client_msg_id="after-restart"), 2)
        async with sm() as db:
            items = list((await db.scalars(select(ConversationItem).order_by(
                ConversationItem.ordinal
            ))).all())
            turns = list((await db.scalars(select(ConversationTurn))).all())
            assert [(item.role, item.content["text"]) for item in items] == [
                ("user", "hi"),
                ("assistant", "hello world"),
                ("user", "next"),
                ("assistant", "hello world"),
            ]
            assert len(turns) == 2
        assert ("usage_update", "historical") in metadata_modes
        assert ("agent_message_chunk", "live") in metadata_modes
    finally:
        await current.close()
        await engine.dispose()

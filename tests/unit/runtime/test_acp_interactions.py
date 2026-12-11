from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
from csm.models import Base, Conversation, RuntimeBinding, RuntimeInteraction, Session
from csm.models.session import SessionStatus, SessionType
from csm.runtime.acp_client import AcpProtocolError, AcpRemoteError
from csm.runtime.acp_interactions import AcpInteractionBroker
from csm.runtime.acp_session import AcpSession
from csm.runtime.store import ConversationStore, StaleInteraction
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

FIXTURE = Path(__file__).parents[2] / "fixtures" / "fake_acp_agent.py"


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
            feature_snapshot=["interactions.permission"],
        )
        db.add(binding)
        await db.commit()
        return engine, sm, conversation.id, binding.id


async def test_permission_roundtrip_is_durable_and_single_answer() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    pending = asyncio.Event()
    interaction_id: str | None = None

    async def on_pending(interaction: RuntimeInteraction) -> None:
        nonlocal interaction_id
        interaction_id = interaction.id
        pending.set()

    broker = AcpInteractionBroker(
        ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id=None,
        on_pending=on_pending,
    )
    session = await AcpSession.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        request_handler=broker.handle_request,
        timeout=1,
    )
    broker.bind_external_session_id(session.session_id)
    try:
        prompt = asyncio.create_task(session.client.request(
            "session/prompt",
            {"sessionId": session.session_id, "prompt": [{"type": "text", "text": "hi"}]},
            timeout=1,
        ))
        await asyncio.wait_for(pending.wait(), 1)
        assert interaction_id is not None
        response = {"outcome": {"outcome": "selected", "optionId": "allow-once"}}
        answered = await broker.answer(interaction_id, revision=1, response=response)
        assert answered.state == "answered"
        assert await prompt == {"stopReason": "end_turn"}
        with pytest.raises(StaleInteraction):
            await broker.answer(interaction_id, revision=1, response=response)
        async with sm() as db:
            persisted = await db.get(RuntimeInteraction, interaction_id)
            assert persisted is not None
            assert persisted.response == response
            assert persisted.state == "answered"
    finally:
        await broker.close()
        await session.close()
        await engine.dispose()


async def test_startup_permission_keeps_early_session_identity_after_answer() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    pending = asyncio.Event()
    interaction_id: str | None = None

    async def on_pending(interaction: RuntimeInteraction) -> None:
        nonlocal interaction_id
        interaction_id = interaction.id
        pending.set()

    broker = AcpInteractionBroker(
        ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id=None,
        on_pending=on_pending,
    )
    try:
        request = asyncio.create_task(broker.handle_request(
            "session/request_permission",
            {
                "sessionId": "early-session",
                "options": [{"optionId": "allow-once", "kind": "allow_once"}],
            },
        ))
        await asyncio.wait_for(pending.wait(), 1)
        assert interaction_id is not None
        await broker.answer(
            interaction_id,
            revision=1,
            response={"outcome": {"outcome": "selected", "optionId": "allow-once"}},
        )
        await request
        with pytest.raises(AcpProtocolError, match="session id changed"):
            broker.bind_external_session_id("different-session")
    finally:
        await broker.close()
        await engine.dispose()


async def test_invalid_permission_choice_does_not_resolve_request() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    pending = asyncio.Event()
    interaction_id: str | None = None

    async def on_pending(interaction: RuntimeInteraction) -> None:
        nonlocal interaction_id
        interaction_id = interaction.id
        pending.set()

    broker = AcpInteractionBroker(
        ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="fake-session",
        on_pending=on_pending,
    )
    request = asyncio.create_task(broker.handle_request(
        "session/request_permission",
        {
            "sessionId": "fake-session",
            "options": [{"optionId": "allow_once"}],
        },
    ))
    try:
        await asyncio.wait_for(pending.wait(), 1)
        assert interaction_id is not None
        with pytest.raises(ValueError, match="not in the offered choices"):
            await broker.answer(
                interaction_id,
                revision=1,
                response={"outcome": {"outcome": "selected", "optionId": "other"}},
            )
        async with sm() as db:
            persisted = await db.get(RuntimeInteraction, interaction_id)
            assert persisted is not None and persisted.state == "pending"
    finally:
        await broker.close()
        with pytest.raises(AcpRemoteError, match="runtime closed"):
            await request
        async with sm() as db:
            persisted = await db.get(RuntimeInteraction, interaction_id)
            assert persisted is not None and persisted.state == "expired"
        await engine.dispose()


async def test_rejected_permission_is_declined_and_cursor_question_is_checked() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    pending: asyncio.Queue[RuntimeInteraction] = asyncio.Queue()

    async def on_pending(interaction: RuntimeInteraction) -> None:
        await pending.put(interaction)

    broker = AcpInteractionBroker(
        ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="fake-session",
        on_pending=on_pending,
    )
    try:
        permission = asyncio.create_task(broker.handle_request(
            "session/request_permission",
            {
                "sessionId": "fake-session",
                "options": [
                    {"optionId": "allow-once", "kind": "allow_once"},
                    {"optionId": "reject-once", "kind": "reject_once"},
                ],
            },
        ))
        permission_row = await asyncio.wait_for(pending.get(), 1)
        refused = {"outcome": {"outcome": "selected", "optionId": "reject-once"}}
        resolved = await broker.answer(permission_row.id, revision=1, response=refused)
        assert resolved.state == "declined"
        assert await permission == refused

        question = asyncio.create_task(broker.handle_request(
            "cursor/ask_question",
            {
                "questions": [{
                    "id": "q1",
                    "options": [{"id": "agent"}, {"id": "plan"}],
                    "allowMultiple": False,
                }],
            },
        ))
        question_row = await asyncio.wait_for(pending.get(), 1)
        with pytest.raises(ValueError, match="unknown option"):
            await broker.answer(
                question_row.id,
                revision=1,
                response={"outcome": {
                    "outcome": "answered",
                    "answers": [{"questionId": "q1", "selectedOptionIds": ["other"]}],
                }},
            )
        with pytest.raises(ValueError, match="only one option"):
            await broker.answer(
                question_row.id,
                revision=1,
                response={"outcome": {
                    "outcome": "answered",
                    "answers": [{
                        "questionId": "q1",
                        "selectedOptionIds": ["agent", "plan"],
                    }],
                }},
            )
        selected = {"outcome": {
            "outcome": "answered",
            "answers": [{"questionId": "q1", "selectedOptionIds": ["plan"]}],
        }}
        resolved = await broker.answer(question_row.id, revision=1, response=selected)
        assert resolved.state == "answered"
        assert await question == selected
    finally:
        await broker.close()
        await engine.dispose()


async def test_opencode_form_capability_and_schema_checked_answer() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    pending: asyncio.Queue[RuntimeInteraction] = asyncio.Queue()

    async def on_pending(interaction: RuntimeInteraction) -> None:
        await pending.put(interaction)

    store = ConversationStore(sm)
    broker = AcpInteractionBroker(
        store,
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="fake-session",
        on_pending=on_pending,
    )
    session = await AcpSession.open(
        (sys.executable, str(FIXTURE)),
        cwd=FIXTURE.parent,
        env={**os.environ, "FAKE_ACP_REQUIRE_FORM": "1"},
        request_handler=broker.handle_request,
        timeout=1,
    )
    try:
        with pytest.raises(AcpRemoteError, match="only ACP form elicitation") as error:
            await broker.handle_request("elicitation/create", {
                "sessionId": "fake-session", "mode": "url",
            })
        assert error.value.code == -32602
        assert await store.pending_interactions(conversation_id) == []
        form = asyncio.create_task(broker.handle_request(
            "elicitation/create",
            {
                "sessionId": "fake-session",
                "mode": "form",
                "requestedSchema": {
                    "type": "object",
                    "properties": {"pm": {"enum": ["bun", "npm"]}},
                    "required": ["pm"],
                },
            },
        ))
        row = await asyncio.wait_for(pending.get(), 1)
        with pytest.raises(ValueError, match="does not match schema"):
            await broker.answer(
                row.id, revision=1,
                response={"action": "accept", "content": {"pm": "other"}},
            )
        accepted = {"action": "accept", "content": {"pm": "bun"}}
        resolved = await broker.answer(row.id, revision=1, response=accepted)
        assert resolved.state == "answered"
        assert await form == accepted
    finally:
        await broker.close()
        await session.close()
        await engine.dispose()

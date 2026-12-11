from __future__ import annotations

import pytest
from csm.models import (
    Base,
    Conversation,
    ConversationChange,
    ConversationItem,
    ConversationTurn,
    RuntimeBinding,
    Session,
)
from csm.models.session import SessionStatus, SessionType
from csm.runtime.acp_client import AcpProtocolError
from csm.runtime.acp_projection import AcpProjection
from csm.runtime.store import ConversationStore
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def _database():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as db:
        conversation = Conversation()
        db.add(conversation)
        await db.flush()
        session = Session(
            cwd="/tmp",
            agent="opencode",
            type=SessionType.INTERACTIVE,
            status=SessionStatus.RUNNING,
        )
        db.add(session)
        await db.flush()
        binding = RuntimeBinding(
            conversation_id=conversation.id,
            session_id=session.id,
            runtime_epoch=1,
            profile_id="acp-v1",
            control_kind="acp",
            event_kind="acp",
            command_snapshot=["opencode", "acp"],
            feature_snapshot=["structured_messages", "history"],
        )
        db.add(binding)
        await db.commit()
        return engine, sm, conversation.id, binding.id


async def _second_binding(sm, conversation_id: str, *, epoch: int = 2) -> str:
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
            runtime_epoch=epoch,
            profile_id="acp-v1",
            control_kind="acp",
            event_kind="acp",
            command_snapshot=["opencode", "acp"],
            feature_snapshot=["structured_messages", "history"],
        )
        db.add(binding)
        await db.commit()
        return binding.id


def _update(kind: str, **payload) -> dict:
    return {
        "sessionId": "external-1",
        "update": {"sessionUpdate": kind, **payload},
    }


async def test_live_projection_and_replay_have_one_canonical_history() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    live = await AcpProjection.create(
        store,
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="external-1",
    )
    try:
        turn_id = await live.begin_prompt("hi")
        await live.on_notification("session/update", _update(
            "user_message_chunk", content={"type": "text", "text": "hi"}
        ))
        for text in ("hel", "lo"):
            await live.on_notification("session/update", _update(
                "agent_message_chunk", content={"type": "text", "text": text}
            ))
        await live.on_notification("session/update", _update(
            "tool_call", toolCallId="call-1", title="Read file", status="pending"
        ))
        await live.on_notification("session/update", _update(
            "tool_call_update", toolCallId="call-1", status="completed",
            rawOutput={"text": "ok"},
        ))
        await live.on_notification("session/update", _update(
            "agent_message_chunk", content={"type": "text", "text": "done"}
        ))
        await live.finish_prompt("end_turn")

        async with sm() as db:
            original_items = list((await db.scalars(select(ConversationItem).order_by(
                ConversationItem.ordinal
            ))).all())
            original_changes = list((await db.scalars(select(ConversationChange))).all())
            turn = await db.get(ConversationTurn, turn_id)
            assert turn is not None and turn.state == "completed"
            assert [(item.kind, item.role) for item in original_items] == [
                ("message", "user"),
                ("message", "assistant"),
                ("tool", "assistant"),
                ("message", "assistant"),
            ]
            assert original_items[1].content["text"] == "hello"
            assert original_items[2].content["rawOutput"] == {"text": "ok"}

        second_id = await _second_binding(sm, conversation_id)
        replay = await AcpProjection.create(
            store,
            conversation_id=conversation_id,
            binding_id=second_id,
            runtime_epoch=2,
            external_session_id="external-1",
            historical=True,
        )
        for kind, payload in (
            ("user_message_chunk", {"content": {"type": "text", "text": "hi"}}),
            ("agent_message_chunk", {"content": {"type": "text", "text": "hello"}}),
            ("tool_call", {"toolCallId": "call-1", "title": "Read file", "status": "pending"}),
            ("tool_call_update", {"toolCallId": "call-1", "status": "completed"}),
            ("agent_message_chunk", {"content": {"type": "text", "text": "done"}}),
        ):
            await replay.on_notification("session/update", _update(kind, **payload))
        await replay.finish_replay()

        async with sm() as db:
            items = list((await db.scalars(select(ConversationItem))).all())
            changes = list((await db.scalars(select(ConversationChange))).all())
            turns = list((await db.scalars(select(ConversationTurn))).all())
            assert len(items) == len(original_items)
            assert len(changes) == len(original_changes)
            assert len(turns) == 1

        await replay.begin_prompt("next")
        await replay.on_notification("session/update", _update(
            "agent_message_chunk", content={"type": "text", "text": "reply"}
        ))
        await replay.finish_prompt("end_turn")
        async with sm() as db:
            assert len(list((await db.scalars(select(ConversationItem))).all())) == 6
            assert len(list((await db.scalars(select(ConversationTurn))).all())) == 2
    finally:
        await engine.dispose()


async def test_projection_rejects_cross_session_updates() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    projector = await AcpProjection.create(
        ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="external-1",
    )
    try:
        with pytest.raises(AcpProtocolError, match="another session"):
            await projector.on_notification("session/update", {
                "sessionId": "external-2",
                "update": {"sessionUpdate": "agent_message_chunk"},
            })
    finally:
        await engine.dispose()


async def test_tool_update_null_fields_preserve_prior_metadata() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    projector = await AcpProjection.create(
        ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="external-1",
    )
    try:
        await projector.begin_prompt("hi")
        await projector.on_notification("session/update", _update(
            "tool_call", toolCallId="call-1", name="read_file",
            title="Reading file", rawOutput={"text": "ok"}, status="pending",
        ))
        await projector.on_notification("session/update", _update(
            "tool_call_update", toolCallId="call-1", name=None,
            rawOutput=None, status="completed",
        ))
        await projector.finish_prompt("end_turn")
        async with sm() as db:
            item = await db.scalar(select(ConversationItem).where(
                ConversationItem.kind == "tool"
            ))
            assert item is not None
            assert item.content["name"] == "read_file"
            assert item.content["title"] == "Reading file"
            assert item.content["rawOutput"] == {"text": "ok"}
            assert item.content["status"] == "completed"
    finally:
        await engine.dispose()


async def test_partial_replay_does_not_reuse_existing_item_or_turn_ids() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    live = await AcpProjection.create(
        store,
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="external-1",
    )
    try:
        await live.begin_prompt("hi")
        await live.on_notification("session/update", _update(
            "agent_message_chunk", text="original answer"
        ))
        await live.finish_prompt("end_turn")
        second_id = await _second_binding(sm, conversation_id)
        replay = await AcpProjection.create(
            store,
            conversation_id=conversation_id,
            binding_id=second_id,
            runtime_epoch=2,
            external_session_id="external-1",
            historical=True,
        )
        # An agent can omit the old user chunk when rebuilding its transcript.
        await replay.on_notification("session/update", _update(
            "agent_message_chunk", text="original answer"
        ))
        await replay.finish_replay()
        await replay.begin_prompt("next")
        await replay.on_notification("session/update", _update(
            "agent_message_chunk", text="new answer"
        ))
        await replay.finish_prompt("end_turn")
        async with sm() as db:
            items = list((await db.scalars(select(ConversationItem).order_by(
                ConversationItem.ordinal
            ))).all())
            turns = list((await db.scalars(select(ConversationTurn))).all())
            assert [(item.role, item.content["text"]) for item in items] == [
                ("user", "hi"),
                ("assistant", "original answer"),
                ("user", "next"),
                ("assistant", "new answer"),
            ]
            assert len(turns) == 2
    finally:
        await engine.dispose()


async def test_shifted_replay_preserves_old_item_and_adds_unseen_history() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    live = await AcpProjection.create(
        store,
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="external-1",
    )
    try:
        await live.begin_prompt("hi")
        await live.on_notification("session/update", _update(
            "agent_message_chunk", text="original answer"
        ))
        await live.finish_prompt("end_turn")
        second_id = await _second_binding(sm, conversation_id)
        replay = await AcpProjection.create(
            store,
            conversation_id=conversation_id,
            binding_id=second_id,
            runtime_epoch=2,
            external_session_id="external-1",
            historical=True,
        )
        # The replay omits the user message and includes an assistant item
        # that was not in the first process's streamed transcript.
        await replay.on_notification("session/update", _update(
            "agent_message_chunk", messageId="new", text="missed prelude"
        ))
        await replay.on_notification("session/update", _update(
            "agent_message_chunk", messageId="old", text="original answer"
        ))
        await replay.finish_replay()
        await replay.begin_prompt("next")
        await replay.finish_prompt("end_turn")
        async with sm() as db:
            items = list((await db.scalars(select(ConversationItem).order_by(
                ConversationItem.ordinal
            ))).all())
            assert [(item.role, item.content["text"]) for item in items] == [
                ("user", "hi"),
                ("assistant", "original answer"),
                ("assistant", "missed prelude"),
                ("user", "next"),
            ]
            assert len({item.id for item in items}) == 4
            assert items[2].turn_id is None
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("replay_status", "expected_phase"),
    [("completed", "complete"), ("failed", "failed")],
)
async def test_replay_resolves_interrupted_tool_with_stable_id(
    replay_status: str, expected_phase: str
) -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    live = await AcpProjection.create(
        store,
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="external-1",
    )
    try:
        turn_id = await live.begin_prompt("work")
        await live.on_notification("session/update", _update(
            "tool_call", toolCallId="call-1", title="Read file", status="pending",
        ))
        second_id = await _second_binding(sm, conversation_id)
        await store.reconcile_previous_runtime(
            conversation_id=conversation_id,
            binding_id=second_id,
            runtime_epoch=2,
        )
        replay = await AcpProjection.create(
            store,
            conversation_id=conversation_id,
            binding_id=second_id,
            runtime_epoch=2,
            external_session_id="external-1",
            historical=True,
        )
        await replay.on_notification("session/update", _update(
            "tool_call", toolCallId="call-1", title="Read file",
            status=replay_status, rawOutput={"text": "done"},
        ))
        await replay.finish_replay()
        async with sm() as db:
            items = list((await db.scalars(select(ConversationItem).order_by(
                ConversationItem.ordinal
            ))).all())
            assert len(items) == 2
            tool = items[1]
            assert tool.turn_id == turn_id
            assert tool.phase == expected_phase and tool.revision == 3
            assert tool.content["rawOutput"] == {"text": "done"}
            assert tool.content["status"] == replay_status
    finally:
        await engine.dispose()


async def test_divergent_message_replay_keeps_partial_and_full_versions() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    live = await AcpProjection.create(
        store,
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="external-1",
    )
    try:
        await live.begin_prompt("work")
        await live.on_notification("session/update", _update(
            "agent_message_chunk", messageId="stable-message", text="partial",
        ))
        second_id = await _second_binding(sm, conversation_id)
        await store.reconcile_previous_runtime(
            conversation_id=conversation_id,
            binding_id=second_id,
            runtime_epoch=2,
        )
        replay = await AcpProjection.create(
            store,
            conversation_id=conversation_id,
            binding_id=second_id,
            runtime_epoch=2,
            external_session_id="external-1",
            historical=True,
        )
        await replay.on_notification("session/update", _update(
            "agent_message_chunk", messageId="stable-message", text="revised answer",
        ))
        await replay.finish_replay()
        async with sm() as db:
            items = list((await db.scalars(select(ConversationItem).order_by(
                ConversationItem.ordinal
            ))).all())
            assert [(item.role, item.content["text"]) for item in items] == [
                ("user", "work"),
                ("assistant", "partial"),
                ("assistant", "revised answer"),
            ]
            assert items[1].phase == "interrupted"
            assert items[2].phase == "complete" and items[2].turn_id is None
            assert items[1].id != items[2].id

        third_id = await _second_binding(sm, conversation_id, epoch=3)
        replay_again = await AcpProjection.create(
            store,
            conversation_id=conversation_id,
            binding_id=third_id,
            runtime_epoch=3,
            external_session_id="external-1",
            historical=True,
        )
        await replay_again.on_notification("session/update", _update(
            "agent_message_chunk", messageId="stable-message", text="revised answer",
        ))
        await replay_again.finish_replay()
        async with sm() as db:
            items = list((await db.scalars(select(ConversationItem))).all())
            assert len(items) == 3
    finally:
        await engine.dispose()


async def test_changed_completed_message_is_preserved_as_new_history() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    store = ConversationStore(sm)
    live = await AcpProjection.create(
        store,
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="external-1",
    )
    try:
        await live.begin_prompt("work")
        await live.on_notification("session/update", _update(
            "agent_message_chunk", messageId="stable-message", text="first answer",
        ))
        await live.finish_prompt("end_turn")
        second_id = await _second_binding(sm, conversation_id)
        replay = await AcpProjection.create(
            store,
            conversation_id=conversation_id,
            binding_id=second_id,
            runtime_epoch=2,
            external_session_id="external-1",
            historical=True,
        )
        await replay.on_notification("session/update", _update(
            "agent_message_chunk", messageId="stable-message", text="edited answer",
        ))
        await replay.finish_replay()
        async with sm() as db:
            items = list((await db.scalars(select(ConversationItem).order_by(
                ConversationItem.ordinal
            ))).all())
            assert [(item.role, item.content["text"]) for item in items] == [
                ("user", "work"),
                ("assistant", "first answer"),
                ("assistant", "edited answer"),
            ]
            assert items[1].id != items[2].id
    finally:
        await engine.dispose()


async def test_non_text_message_and_unfinished_tool_survive_turn_cancel() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    projection = await AcpProjection.create(
        ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="external-1",
    )
    try:
        await projection.begin_prompt("draw")
        await projection.on_notification("session/update", _update(
            "tool_call", toolCallId="image-1", title="Generate", status="in_progress"
        ))
        await projection.on_notification("session/update", _update(
            "agent_message_chunk",
            content={"type": "image", "mimeType": "image/png", "data": "abc"},
        ))
        await projection.finish_prompt("cancelled")
        async with sm() as db:
            items = list((await db.scalars(select(ConversationItem).order_by(
                ConversationItem.ordinal
            ))).all())
            assert items[1].kind == "tool" and items[1].phase == "cancelled"
            assert items[2].kind == "message" and items[2].phase == "cancelled"
            assert items[2].content["blocks"] == [
                {"type": "image", "mimeType": "image/png", "data": "abc"}
            ]
    finally:
        await engine.dispose()


async def test_cursor_todos_and_task_notifications_enter_shared_items() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    projection = await AcpProjection.create(
        ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="external-1",
    )
    try:
        await projection.begin_prompt("work")
        await projection.on_notification("cursor/update_todos", {
            "toolCallId": "todo-1",
            "merge": False,
            "todos": [{"id": "a", "content": "First", "status": "pending"}],
        })
        await projection.on_notification("cursor/update_todos", {
            "toolCallId": "todo-1",
            "merge": True,
            "todos": [{"id": "a", "content": "First", "status": "completed"}],
        })
        await projection.on_notification("cursor/task", {
            "toolCallId": "task-1", "description": "Explore repository"
        })
        await projection.finish_prompt("end_turn")
        async with sm() as db:
            items = list((await db.scalars(select(ConversationItem).order_by(
                ConversationItem.ordinal
            ))).all())
            assert [item.kind for item in items] == ["message", "plan", "tool"]
            assert items[1].content["todos"] == [
                {"id": "a", "content": "First", "status": "completed"}
            ]
            assert items[2].source_ref == "task-1"
            assert items[2].content["cursorMethod"] == "cursor/task"
    finally:
        await engine.dispose()


async def test_cursor_todo_updates_are_scoped_by_tool_call() -> None:
    engine, sm, conversation_id, binding_id = await _database()
    projection = await AcpProjection.create(
        ConversationStore(sm),
        conversation_id=conversation_id,
        binding_id=binding_id,
        runtime_epoch=1,
        external_session_id="external-1",
    )
    try:
        await projection.begin_prompt("work")
        for tool_id, todo_id in (("call-1", "a"), ("call-2", "b")):
            await projection.on_notification("cursor/update_todos", {
                "toolCallId": tool_id,
                "merge": False,
                "todos": [{"id": todo_id, "content": todo_id, "status": "pending"}],
            })
        await projection.on_notification("cursor/update_todos", {
            "toolCallId": "call-1",
            "merge": True,
            "todos": [{"id": "a", "content": "a", "status": "completed"}],
        })
        await projection.finish_prompt("end_turn")
        async with sm() as db:
            plans = list((await db.scalars(select(ConversationItem).where(
                ConversationItem.kind == "plan"
            ).order_by(ConversationItem.ordinal))).all())
            assert [(plan.source_ref, plan.content["todos"][0]["id"]) for plan in plans] == [
                ("call-1", "a"), ("call-2", "b")
            ]
            assert plans[0].content["todos"][0]["status"] == "completed"
            assert plans[1].content["todos"][0]["status"] == "pending"
    finally:
        await engine.dispose()

from __future__ import annotations

from csm.models import Base, Conversation, RuntimeBinding, Session
from csm.models.session import SessionStatus, SessionType
from csm.runtime import ControlKind, EventKind, SessionFeature
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def test_session_loads_immutable_runtime_snapshot() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)

    async with sm() as db:
        conversation = Conversation(title="thread")
        session = Session(
            cwd="/tmp",
            agent="opencode",
            type=SessionType.INTERACTIVE,
            status=SessionStatus.RUNNING,
        )
        db.add_all([conversation, session])
        await db.flush()
        db.add(RuntimeBinding(
            conversation_id=conversation.id,
            session_id=session.id,
            runtime_epoch=1,
            profile_id="acp-v1",
            profile_schema_version=1,
            control_kind="acp",
            event_kind="acp",
            protocol_version="1",
            command_snapshot=["opencode", "acp"],
            feature_snapshot=["structured_messages", "live_deltas"],
        ))
        await db.commit()

    async with sm() as db:
        loaded = (await db.execute(select(Session))).scalar_one()
        binding = loaded.runtime_binding
        assert binding is not None
        profile = binding.as_profile()
        assert binding.conversation_id == conversation.id
        assert profile.control is ControlKind.ACP
        assert profile.events is EventKind.ACP
        assert profile.command == ("opencode", "acp")
        assert SessionFeature.STRUCTURED_MESSAGES in profile.features

    await engine.dispose()


async def test_runtime_epoch_is_unique_per_conversation() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)

    async with sm() as db:
        conversation = Conversation()
        sessions = [
            Session(
                cwd="/tmp",
                agent="claude",
                type=SessionType.INTERACTIVE,
                status=SessionStatus.EXITED,
            )
            for _ in range(2)
        ]
        db.add_all([conversation, *sessions])
        await db.flush()
        for epoch, session in enumerate(sessions, start=1):
            db.add(RuntimeBinding(
                conversation_id=conversation.id,
                session_id=session.id,
                runtime_epoch=epoch,
                profile_id="classic-pty-artifact-v1",
                control_kind="pty",
                event_kind="artifact",
                command_snapshot=["claude"],
                feature_snapshot=["structured_messages"],
            ))
        await db.commit()

    async with sm() as db:
        bindings = list((await db.scalars(
            select(RuntimeBinding).order_by(RuntimeBinding.runtime_epoch)
        )).all())
        assert [binding.runtime_epoch for binding in bindings] == [1, 2]
        assert len({binding.conversation_id for binding in bindings}) == 1

    await engine.dispose()

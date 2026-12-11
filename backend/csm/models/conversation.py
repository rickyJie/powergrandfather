"""Stable conversation identity and per-process runtime bindings."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from csm.models.base import Base
from csm.runtime.contracts import (
    ControlKind,
    EventKind,
    RuntimeProfile,
    SessionFeature,
)
from csm.utils.time import now_utc_naive

if TYPE_CHECKING:
    from csm.models.session import Session


class Conversation(Base):
    """Logical thread that survives process exit and resume."""

    __tablename__ = "conversation"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    title_manual: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default="0"
    )
    unread_count: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, server_default="0"
    )
    last_activity_ts: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc_naive, onupdate=now_utc_naive
    )
    next_stream_seq: Mapped[int] = mapped_column(
        Integer, default=1, nullable=False, server_default="1"
    )
    session_usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    session_usage_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class RuntimeBinding(Base):
    """Immutable runtime/profile snapshot for one managed Session process."""

    __tablename__ = "runtime_binding"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "runtime_epoch", name="uq_runtime_binding_epoch"
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversation.id", ondelete="CASCADE"), index=True
    )
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("session.id", ondelete="CASCADE"), unique=True, index=True
    )
    runtime_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    profile_id: Mapped[str] = mapped_column(String(100), nullable=False)
    profile_schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )
    control_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    event_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    protocol_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    command_snapshot: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    feature_snapshot: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc_naive)

    session: Mapped[Session] = relationship(back_populates="runtime_binding")

    def as_profile(self) -> RuntimeProfile:
        """Rehydrate the persisted snapshot without consulting current config."""

        return RuntimeProfile(
            schema_version=self.profile_schema_version,
            id=self.profile_id,
            label=self.profile_id,
            control=ControlKind(self.control_kind),
            events=EventKind(self.event_kind),
            command=tuple(self.command_snapshot),
            features=frozenset(SessionFeature(value) for value in self.feature_snapshot),
        )


class ConversationTurn(Base):
    __tablename__ = "conversation_turn"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversation.id", ondelete="CASCADE"), index=True
    )
    binding_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("runtime_binding.id", ondelete="CASCADE"), index=True
    )
    runtime_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc_naive)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    turn_usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    raw_usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class ConversationItem(Base):
    __tablename__ = "conversation_item"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "ordinal", name="uq_conversation_item_ordinal"
        ),
    )

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversation.id", ondelete="CASCADE"), index=True
    )
    turn_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("conversation_turn.id", ondelete="SET NULL"), nullable=True
    )
    parent_item_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    role: Mapped[str | None] = mapped_column(String(20), nullable=True)
    scope: Mapped[str] = mapped_column(String(80), nullable=False, server_default="root")
    phase: Mapped[str] = mapped_column(String(20), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    preview_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str | None] = mapped_column(String(40), nullable=True)
    source_ref: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc_naive, onupdate=now_utc_naive
    )
    final_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SourceUpdateReceipt(Base):
    __tablename__ = "source_update_receipt"
    __table_args__ = (
        UniqueConstraint(
            "binding_id",
            "runtime_epoch",
            "source_update_id",
            name="uq_source_update_identity",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    binding_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("runtime_binding.id", ondelete="CASCADE"), index=True
    )
    runtime_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    source_update_id: Mapped[str] = mapped_column(String(200), nullable=False)
    ingest_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    result: Mapped[str] = mapped_column(String(24), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc_naive)


class ConversationChange(Base):
    __tablename__ = "conversation_change"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "stream_seq", name="uq_conversation_stream_seq"
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversation.id", ondelete="CASCADE"), index=True
    )
    stream_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    change_type: Mapped[str] = mapped_column(String(40), nullable=False)
    item_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    turn_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc_naive)


class RuntimeCommand(Base):
    __tablename__ = "runtime_command"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "client_msg_id", name="uq_runtime_command_client_msg"
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversation.id", ondelete="CASCADE"), index=True
    )
    binding_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("runtime_binding.id", ondelete="CASCADE"), index=True
    )
    runtime_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    client_msg_id: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc_naive, onupdate=now_utc_naive
    )


class RuntimeInteraction(Base):
    __tablename__ = "runtime_interaction"
    __table_args__ = (
        UniqueConstraint(
            "binding_id", "external_request_id", name="uq_runtime_interaction_request"
        ),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversation.id", ondelete="CASCADE"), index=True
    )
    binding_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("runtime_binding.id", ondelete="CASCADE"), index=True
    )
    runtime_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    external_request_id: Mapped[str] = mapped_column(String(100), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    response: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc_naive)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

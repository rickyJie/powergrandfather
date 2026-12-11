"""conversation identity and immutable runtime binding snapshots

Revision ID: c3d4e5f6a711
Revises: b2c3d4e5f610
Create Date: 2026-09-29
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from typing import Any

import sqlalchemy as sa

from alembic import op

revision = "c3d4e5f6a711"
down_revision = "b2c3d4e5f610"
branch_labels = None
depends_on = None


def _legacy_snapshot(agent: str) -> tuple[str, str, str, list[str]]:
    if agent in {"claude", "codex"}:
        return (
            "classic-pty-artifact-v1",
            "pty",
            "artifact",
            [
                "history",
                "plans",
                "raw_terminal",
                "resume",
                "structured_messages",
                "tools",
            ],
        )
    return (
        "classic-pty-none-v1",
        "pty",
        "none",
        ["raw_terminal"],
    )


def _components(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group persisted resume links without inferring from cwd or agent id."""

    by_id = {str(row["id"]): row for row in rows}
    parent = {session_id: session_id for session_id in by_id}

    def find(value: str) -> str:
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(left: str, right: str) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    for row in rows:
        successor = row.get("superseded_by")
        if successor and str(successor) in by_id:
            union(str(row["id"]), str(successor))

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for session_id, row in by_id.items():
        grouped[find(session_id)].append(row)
    return list(grouped.values())


def upgrade() -> None:
    op.create_table(
        "conversation",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=True),
        sa.Column("title_manual", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("unread_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_activity_ts", sa.DateTime(), nullable=True),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("next_stream_seq", sa.Integer(), server_default="1", nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "runtime_binding",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("conversation_id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("runtime_epoch", sa.Integer(), nullable=False),
        sa.Column("profile_id", sa.String(length=100), nullable=False),
        sa.Column(
            "profile_schema_version", sa.Integer(), server_default="1", nullable=False
        ),
        sa.Column("control_kind", sa.String(length=16), nullable=False),
        sa.Column("event_kind", sa.String(length=16), nullable=False),
        sa.Column("protocol_version", sa.String(length=32), nullable=True),
        sa.Column("command_snapshot", sa.JSON(), nullable=False),
        sa.Column("feature_snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversation.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["session_id"], ["session.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "conversation_id", "runtime_epoch", name="uq_runtime_binding_epoch"
        ),
        sa.UniqueConstraint("session_id"),
    )
    op.create_index(
        "ix_runtime_binding_conversation_id",
        "runtime_binding",
        ["conversation_id"],
    )
    op.create_index(
        "ix_runtime_binding_session_id", "runtime_binding", ["session_id"]
    )
    op.create_table(
        "conversation_turn",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("conversation_id", sa.String(length=36), nullable=False),
        sa.Column("binding_id", sa.String(length=36), nullable=False),
        sa.Column("runtime_epoch", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["binding_id"], ["runtime_binding.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversation.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_conversation_turn_binding_id", "conversation_turn", ["binding_id"]
    )
    op.create_index(
        "ix_conversation_turn_conversation_id",
        "conversation_turn",
        ["conversation_id"],
    )
    op.create_table(
        "conversation_item",
        sa.Column("id", sa.String(length=100), nullable=False),
        sa.Column("conversation_id", sa.String(length=36), nullable=False),
        sa.Column("turn_id", sa.String(length=36), nullable=True),
        sa.Column("parent_item_id", sa.String(length=100), nullable=True),
        sa.Column("kind", sa.String(length=40), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=True),
        sa.Column("scope", sa.String(length=80), server_default="root", nullable=False),
        sa.Column("phase", sa.String(length=20), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("preview_text", sa.Text(), nullable=True),
        sa.Column("source", sa.String(length=40), nullable=True),
        sa.Column("source_ref", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("final_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversation.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"], ["conversation_turn.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "conversation_id", "ordinal", name="uq_conversation_item_ordinal"
        ),
    )
    op.create_index(
        "ix_conversation_item_conversation_id",
        "conversation_item",
        ["conversation_id"],
    )
    op.create_table(
        "source_update_receipt",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("binding_id", sa.String(length=36), nullable=False),
        sa.Column("runtime_epoch", sa.Integer(), nullable=False),
        sa.Column("source_update_id", sa.String(length=200), nullable=False),
        sa.Column("ingest_mode", sa.String(length=16), nullable=False),
        sa.Column("result", sa.String(length=24), nullable=False),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["binding_id"], ["runtime_binding.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "binding_id",
            "runtime_epoch",
            "source_update_id",
            name="uq_source_update_identity",
        ),
    )
    op.create_index(
        "ix_source_update_receipt_binding_id",
        "source_update_receipt",
        ["binding_id"],
    )
    op.create_table(
        "conversation_change",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("conversation_id", sa.String(length=36), nullable=False),
        sa.Column("stream_seq", sa.Integer(), nullable=False),
        sa.Column("change_type", sa.String(length=40), nullable=False),
        sa.Column("item_id", sa.String(length=100), nullable=True),
        sa.Column("turn_id", sa.String(length=36), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversation.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "conversation_id", "stream_seq", name="uq_conversation_stream_seq"
        ),
    )
    op.create_index(
        "ix_conversation_change_conversation_id",
        "conversation_change",
        ["conversation_id"],
    )
    op.create_table(
        "runtime_command",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("conversation_id", sa.String(length=36), nullable=False),
        sa.Column("binding_id", sa.String(length=36), nullable=False),
        sa.Column("runtime_epoch", sa.Integer(), nullable=False),
        sa.Column("client_msg_id", sa.String(length=100), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["binding_id"], ["runtime_binding.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversation.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "conversation_id", "client_msg_id", name="uq_runtime_command_client_msg"
        ),
    )
    op.create_index(
        "ix_runtime_command_binding_id", "runtime_command", ["binding_id"]
    )
    op.create_index(
        "ix_runtime_command_conversation_id",
        "runtime_command",
        ["conversation_id"],
    )
    op.create_table(
        "runtime_interaction",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("conversation_id", sa.String(length=36), nullable=False),
        sa.Column("binding_id", sa.String(length=36), nullable=False),
        sa.Column("runtime_epoch", sa.Integer(), nullable=False),
        sa.Column("external_request_id", sa.String(length=100), nullable=False),
        sa.Column("revision", sa.Integer(), server_default="1", nullable=False),
        sa.Column("kind", sa.String(length=40), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("response", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["binding_id"], ["runtime_binding.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversation.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "binding_id",
            "external_request_id",
            name="uq_runtime_interaction_request",
        ),
    )
    op.create_index(
        "ix_runtime_interaction_binding_id",
        "runtime_interaction",
        ["binding_id"],
    )
    op.create_index(
        "ix_runtime_interaction_conversation_id",
        "runtime_interaction",
        ["conversation_id"],
    )

    bind = op.get_bind()
    rows = [dict(row) for row in bind.execute(sa.text(
        "SELECT id, title, title_manual, unread_count, last_activity_ts, "
        "archived_at, started_at, ended_at, agent, superseded_by FROM session"
    )).mappings()]
    if not rows:
        return

    conversations: list[dict[str, Any]] = []
    bindings: list[dict[str, Any]] = []
    for component in _components(rows):
        ordered = sorted(
            component,
            key=lambda row: (str(row.get("started_at") or ""), str(row["id"])),
        )
        tail = next(
            (row for row in reversed(ordered) if not row.get("superseded_by")),
            ordered[-1],
        )
        conversation_id = str(uuid.uuid4())
        created_at = ordered[0].get("started_at")
        updated_at = (
            tail.get("last_activity_ts")
            or tail.get("ended_at")
            or tail.get("started_at")
            or created_at
        )
        conversations.append({
            "id": conversation_id,
            "title": tail.get("title"),
            "title_manual": bool(tail.get("title_manual")),
            "unread_count": int(tail.get("unread_count") or 0),
            "last_activity_ts": tail.get("last_activity_ts"),
            "archived_at": tail.get("archived_at"),
            "created_at": created_at,
            "updated_at": updated_at,
        })
        for epoch, row in enumerate(ordered, start=1):
            profile_id, control, events, features = _legacy_snapshot(
                str(row.get("agent") or "claude")
            )
            bindings.append({
                "id": str(uuid.uuid4()),
                "conversation_id": conversation_id,
                "session_id": str(row["id"]),
                "runtime_epoch": epoch,
                "profile_id": profile_id,
                "profile_schema_version": 1,
                "control_kind": control,
                "event_kind": events,
                "protocol_version": None,
                "command_snapshot": [str(row.get("agent") or "claude")],
                "feature_snapshot": features,
                "created_at": row.get("started_at") or created_at,
            })

    conversation_table = sa.table(
        "conversation",
        sa.column("id", sa.String),
        sa.column("title", sa.String),
        sa.column("title_manual", sa.Boolean),
        sa.column("unread_count", sa.Integer),
        # Raw SQLite SELECT values are strings in older installations. Use
        # untyped string bind params so the migration preserves them verbatim
        # instead of DateTime's Python-only input processor rejecting them.
        sa.column("last_activity_ts", sa.String),
        sa.column("archived_at", sa.String),
        sa.column("created_at", sa.String),
        sa.column("updated_at", sa.String),
    )
    runtime_binding_table = sa.table(
        "runtime_binding",
        sa.column("id", sa.String),
        sa.column("conversation_id", sa.String),
        sa.column("session_id", sa.String),
        sa.column("runtime_epoch", sa.Integer),
        sa.column("profile_id", sa.String),
        sa.column("profile_schema_version", sa.Integer),
        sa.column("control_kind", sa.String),
        sa.column("event_kind", sa.String),
        sa.column("protocol_version", sa.String),
        sa.column("command_snapshot", sa.JSON),
        sa.column("feature_snapshot", sa.JSON),
        sa.column("created_at", sa.String),
    )
    op.bulk_insert(conversation_table, conversations)
    op.bulk_insert(runtime_binding_table, bindings)


def downgrade() -> None:
    op.drop_index(
        "ix_runtime_interaction_conversation_id", table_name="runtime_interaction"
    )
    op.drop_index(
        "ix_runtime_interaction_binding_id", table_name="runtime_interaction"
    )
    op.drop_table("runtime_interaction")
    op.drop_index(
        "ix_runtime_command_conversation_id", table_name="runtime_command"
    )
    op.drop_index("ix_runtime_command_binding_id", table_name="runtime_command")
    op.drop_table("runtime_command")
    op.drop_index(
        "ix_conversation_change_conversation_id", table_name="conversation_change"
    )
    op.drop_table("conversation_change")
    op.drop_index(
        "ix_source_update_receipt_binding_id", table_name="source_update_receipt"
    )
    op.drop_table("source_update_receipt")
    op.drop_index(
        "ix_conversation_item_conversation_id", table_name="conversation_item"
    )
    op.drop_table("conversation_item")
    op.drop_index(
        "ix_conversation_turn_conversation_id", table_name="conversation_turn"
    )
    op.drop_index("ix_conversation_turn_binding_id", table_name="conversation_turn")
    op.drop_table("conversation_turn")
    op.drop_index("ix_runtime_binding_session_id", table_name="runtime_binding")
    op.drop_index("ix_runtime_binding_conversation_id", table_name="runtime_binding")
    op.drop_table("runtime_binding")
    op.drop_table("conversation")

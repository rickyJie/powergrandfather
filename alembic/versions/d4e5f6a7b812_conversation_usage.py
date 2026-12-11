"""persist ACP turn tokens and session context usage

Revision ID: d4e5f6a7b812
Revises: c3d4e5f6a711
Create Date: 2026-10-08
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "d4e5f6a7b812"
down_revision = "c3d4e5f6a711"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("conversation", sa.Column("session_usage", sa.JSON(), nullable=True))
    op.add_column("conversation", sa.Column("session_usage_at", sa.DateTime(), nullable=True))
    op.add_column("conversation_turn", sa.Column("turn_usage", sa.JSON(), nullable=True))
    op.add_column("conversation_turn", sa.Column("raw_usage", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("conversation_turn", "raw_usage")
    op.drop_column("conversation_turn", "turn_usage")
    op.drop_column("conversation", "session_usage_at")
    op.drop_column("conversation", "session_usage")

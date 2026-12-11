"""memory_entry — cross-agent durable memory store

CSM-owned facts materialised into each CLI's own memory store (claude's
`projects/<slug>/memory/`, codex's `memories/MEMORY.md`) rather than into
its always-loaded config file. Separate from `instruction` because the
cost model differs: an instruction is paid for on every turn, a memory is
paid for only when retrieved.

Revision ID: z9a0b1c2d408
Revises: y8z9a0b1c307
Create Date: 2026-09-23
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "z9a0b1c2d408"
down_revision = "y8z9a0b1c307"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "memory_entry",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("project_cwd", sa.Text(), nullable=True),
        sa.Column("origin", sa.String(length=32), server_default="manual", nullable=False),
        sa.Column("origin_ref", sa.Text(), nullable=True),
        sa.Column("share_scope", sa.JSON(), server_default="[]", nullable=False),
        sa.Column("last_synced_hashes", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key", name="uq_memory_entry_key"),
    )
    op.create_index("ix_memory_entry_project", "memory_entry", ["project_cwd"])


def downgrade() -> None:
    op.drop_index("ix_memory_entry_project", table_name="memory_entry")
    op.drop_table("memory_entry")

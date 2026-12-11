"""session.allow_background — opt-in to Claude's background mode

Claude Code's background mode (`/background`, `--bg`, Ctrl+B mid-tool) hands a
running conversation to its own daemon: a process CSM did not spawn, carrying
none of CSM's hooks, writing a transcript no row is bound to. The row then
shows "waiting for input" while the work runs, and NEW_MESSAGE bodies are
never repaired. CSM therefore spawns claude with the mode disabled unless the
session opted in. Persisted so a resume keeps the choice.

Existing rows default to 0, which is what every resume from now on gets.

Revision ID: b2c3d4e5f610
Revises: a1b2c3d4e509
Create Date: 2026-09-24
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "b2c3d4e5f610"
down_revision = "a1b2c3d4e509"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("session") as batch:
        batch.add_column(
            sa.Column("allow_background", sa.Boolean(), nullable=False, server_default="0")
        )


def downgrade() -> None:
    with op.batch_alter_table("session") as batch:
        batch.drop_column("allow_background")

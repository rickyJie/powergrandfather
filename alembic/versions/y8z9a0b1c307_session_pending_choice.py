"""session.pending_choice — the picker a session is blocked on

Captured from the PreToolUse hook rather than derived from the transcript.
The transcript normally carries an unanswered tool_use immediately, but a
session on 2026-08-31 stalled its writes for 40 minutes and the whole
assistant turn only landed once the question was answered elsewhere. The
mobile client renders from the transcript, so it had a session it knew was
blocked and nothing to show. The hook fires when the picker appears and
carries the full questions/options payload.

Revision ID: y8z9a0b1c307
Revises: x7y8z9a0b206
Create Date: 2026-08-31
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "y8z9a0b1c307"
down_revision = "x7y8z9a0b206"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("session", sa.Column("pending_choice", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("session", "pending_choice")

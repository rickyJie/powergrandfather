"""session launcher column + session_cli user overrides

Two changes, one migration, because they land together as the session module's
agent-CLI feature:

- `session.launcher` records the catalogue launcher (e.g. "stepcode") that
  wrapped a spawn. Nullable, NULL meaning "native". argv is not persisted
  anywhere, so without this a resume would quietly rebuild the unwrapped
  command — same session, different gateway, different bill, no notice.

- `session_cli` holds only what the user decides on top of the code-owned
  catalogue: enable/disable an entry, or define one the catalogue lacks.
  Deliberately not a mirror of the YAML; copying built-ins in at boot would
  create a second source of truth that goes stale the moment the file is
  edited.

Revision ID: x7y8z9a0b206
Revises: w6x7y8z9a105
Create Date: 2026-08-31
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "x7y8z9a0b206"
down_revision = "w6x7y8z9a105"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("session", sa.Column("launcher", sa.String(length=32), nullable=True))
    op.create_table(
        "session_cli",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "user_defined", sa.Boolean(), nullable=False, server_default="0"
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("label", sa.String(length=128), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=True),
        sa.Column("bins", sa.JSON(), nullable=True),
        sa.Column("argv", sa.JSON(), nullable=True),
        sa.Column("wraps", sa.JSON(), nullable=True),
        sa.Column("homepage", sa.String(length=512), nullable=True),
        sa.Column("caveat", sa.String(length=1024), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("session_cli")
    op.drop_column("session", "launcher")

"""seed the `memory_store` sync_config row

Memory fanout used to run on every 60s scheduler iteration, outside the
module system: the Auto-sync switch read OFF while memories kept being
delivered. It now rides `_should_tick_now()` like every other module, which
means it needs a `sync_config` row to be governed by.

The row is seeded from whichever module row already exists so an install
with Auto-sync ON keeps its cadence, and one with it OFF stays off — a
migration that reset the interval to a default would silently turn
scheduled delivery on for someone who had switched it off.

`enrolled_agents` is left empty on purpose. Delivery scope is per entry
(`memory_entry.share_scope`), and the scheduler reads only `enabled` from
this row; seeding a plausible-looking agent list would imply a second gate
that nothing consults.

Revision ID: a1b2c3d4e509
Revises: z9a0b1c2d408
Create Date: 2026-09-23
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "a1b2c3d4e509"
down_revision = "z9a0b1c2d408"
branch_labels = None
depends_on = None

MODULE = "memory_store"


def upgrade() -> None:
    conn = op.get_bind()
    exists = conn.execute(
        sa.text("SELECT 1 FROM sync_config WHERE module = :m"), {"m": MODULE}
    ).first()
    if exists:
        return

    # Inherit the cadence the user already chose, resolved per ROW before
    # comparing. Taking MAX of each column independently mixes units: rows
    # of [memory 24h] and [mcp 5min] yield (24h, 5min), and minutes take
    # precedence in the scheduler — so "inherit the longest" would have
    # produced the shortest interval in the table. Longest rather than
    # shortest because the UI writes one value to every module, so they
    # agree in practice, and where they don't, the conservative read of
    # "how often did you ask for background work" is the slower one.
    rows = conn.execute(
        sa.text(
            "SELECT COALESCE(tick_interval_hours, 0), "
            "       COALESCE(tick_interval_minutes, 0) FROM sync_config"
        )
    ).fetchall()
    effective = [(m or h * 60) for h, m in rows]
    slowest = max([e for e in effective if e > 0], default=0)
    # Store back in whichever unit represents it exactly.
    hours, minutes = (slowest // 60, 0) if slowest % 60 == 0 else (0, slowest)

    conn.execute(
        sa.text(
            "INSERT INTO sync_config "
            "(module, enrolled_agents, poll_interval_sec, enabled, "
            " updated_at, sync_mode, tick_interval_hours, "
            " tick_interval_minutes, resource_allowlist) "
            "VALUES (:m, '[]', 30, 1, CURRENT_TIMESTAMP, 'agent', :h, :mi, NULL)"
        ),
        {"m": MODULE, "h": hours, "mi": minutes},
    )


def downgrade() -> None:
    op.get_bind().execute(
        sa.text("DELETE FROM sync_config WHERE module = :m"), {"m": MODULE}
    )

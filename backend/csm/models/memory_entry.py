"""MemoryEntry ORM model — one durable cross-agent memory fact.

Distinct from `Instruction` on purpose. An Instruction is a static rule
materialised as a marker block inside the agent's ALWAYS-LOADED config
file (`~/.claude/CLAUDE.md` / `~/.codex/AGENTS.md`); it costs context on
every single turn whether or not it is relevant. A MemoryEntry is a fact
materialised into the CLI's own long-term MEMORY STORE, where only a
one-line hook sits in the always-loaded index and the body is fetched on
demand — by claude's recall, by codex's `rg` over its registry.

Mixing the two would tax every turn with the whole corpus, which is the
growth problem this table exists to avoid. See
`docs/backends/session_memory_sync_spec.md` §1.

`key` is the cross-agent primary key and doubles as the on-disk filename
stem (`csm_<key>.md`) and the marker id, so it must match
`^[a-z0-9][a-z0-9-]{0,63}$` — enforced by `MemoryStore.normalise_key`.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from csm.models.base import Base
from csm.utils.time import now_utc_naive


class MemoryEntry(Base):
    __tablename__ = "memory_entry"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Stable cross-agent identity. Also the filename stem and marker id.
    key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)

    title: Mapped[str] = mapped_column(String(200), nullable=False)

    # One-line hook. This is what lands in the always-loaded index, so it
    # is the only part of a memory that costs context unconditionally.
    summary: Mapped[str] = mapped_column(Text, nullable=False)

    # Full markdown body. Fetched on demand, never in the index.
    body: Mapped[str] = mapped_column(Text, nullable=False)

    # feedback | project | user | reference — mirrors claude's own
    # frontmatter `metadata.type`, so ingested rows round-trip.
    kind: Mapped[str] = mapped_column(String(32), default="project", nullable=False)

    # Repository root this fact applies to. NULL = global.
    project_cwd: Mapped[str | None] = mapped_column(Text, nullable=True)

    # manual | claude | codex — who authored it.
    origin: Mapped[str] = mapped_column(
        String(32), default="manual", server_default="manual", nullable=False,
    )
    # Source filename / session id, for audit on ingested rows.
    origin_ref: Mapped[str | None] = mapped_column(Text, nullable=True)

    # JSON list of adapter names authorised to receive this entry.
    share_scope: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default="[]", nullable=False,
    )

    # Per-agent last-known content hash OR sentinel
    # ('UNSUPPORTED' | 'UNKNOWN' | 'DIVERGED:<hex>').
    # Semantics are shared with the sync subsystem — see
    # `csm.modules.sync.sentinels`; do not invent a parallel vocabulary.
    last_synced_hashes: Mapped[dict[str, Any]] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False,
    )

    # Logical delete. A non-NULL value means "strip from every agent on the
    # next fanout but keep the row" — a hard delete would lose the audit
    # trail AND the knowledge of which agents still carry a stale copy.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc_naive, nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=now_utc_naive, onupdate=now_utc_naive, nullable=False,
    )

    __table_args__ = (
        Index("ix_memory_entry_project", "project_cwd"),
    )

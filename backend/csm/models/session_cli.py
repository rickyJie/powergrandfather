"""SessionCli ORM model — user overrides for the agent-CLI catalogue.

The catalogue itself (`csm/data/agent_clis.yaml`) is code-owned data, not DB
state: it is a curated description of what exists in the world, refreshed by
editing a file. This table holds only what the *user* decides on top of it, and
serves two jobs with one shape:

  user_defined=False — an override row for a catalogue entry. Right now that
                       means `enabled`: hide a CLI you have installed but never
                       want offered in New Session.
  user_defined=True  — an entry the catalogue has never heard of. This is the
                       escape hatch that makes a stale catalogue a nuisance
                       rather than a wall, and it is why guessing at binary
                       names in the YAML is safe.

Deliberately NOT a mirror of the catalogue. Copying built-in rows into the DB
at boot would create a second source of truth that silently goes stale the
moment the YAML is edited — the exact divergence this design exists to avoid.
Absence of a row means "catalogue default", which is why `enabled` defaults to
true and a missing row is not an error.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from csm.models.base import Base
from csm.utils.time import now_utc_naive


class SessionCli(Base):
    __tablename__ = "session_cli"

    # Catalogue id for an override, or the user's chosen id for a custom entry.
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_defined: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    # Below are meaningful only for user_defined rows; override rows leave them
    # NULL and inherit everything from the catalogue.
    label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    bins: Mapped[list | None] = mapped_column(JSON, nullable=True)
    argv: Mapped[list | None] = mapped_column(JSON, nullable=True)
    wraps: Mapped[list | None] = mapped_column(JSON, nullable=True)
    homepage: Mapped[str | None] = mapped_column(String(512), nullable=True)
    caveat: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=now_utc_naive
    )

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        kind = "custom" if self.user_defined else "override"
        return f"<SessionCli {self.id!r} {kind} enabled={self.enabled}>"


__all__ = ["SessionCli"]

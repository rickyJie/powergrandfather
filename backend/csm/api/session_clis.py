"""`/api/session-clis` — the agent-CLI catalogue, as the session module sees it.

Distinct from `/api/backends`, which reports registered adapters and their
probe state. This endpoint reports the curated CLI catalogue, user overrides,
installed binaries, and optional runtime profiles. An external CLI can offer
ACP chat while its legacy adapter still handles PTY input.

Settings renders both, merged, so the difference is visible where the choice is
made rather than discovered afterwards.

Three sources feed the list, in order:
  1. `csm/data/agent_clis.yaml` — curated, code-owned, includes entries you do
     NOT have installed (a list is the only thing that can tell you what to go
     get; detection by definition cannot).
  2. `session_cli` rows — the user's enable/disable and custom entries.
  3. `discover_unlisted()` — a narrow scan of the few directories agent CLIs
     install into, surfaced as *candidates* only. Never auto-enabled: all it
     can honestly claim is "an executable with this name exists here".
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from csm.backends.catalogue import (
    CliSpec,
    detect,
    discover_unlisted,
    load_catalogue,
    resolve_binary,
)
from csm.models import SessionCli
from csm.runtime import runtime_profile_to_dict

router = APIRouter(prefix="/api/session-clis", tags=["session-clis"])


def _sm(request: Request):
    sm = getattr(request.app.state, "sessionmaker", None)
    if sm is None:
        raise HTTPException(status_code=503, detail="database not initialized")
    return sm


def _spec_from_row(row: SessionCli) -> CliSpec:
    return CliSpec(
        id=row.id,
        label=row.label or row.id,
        kind=row.kind or "external",
        bins=tuple(row.bins or [row.id]),
        argv=tuple(row.argv or ["{bin}"]),
        vendor="user-defined",
        homepage=row.homepage,
        caveat=row.caveat,
        confidence="user",
        wraps=frozenset(row.wraps or []),
    )


def _serialize(spec: CliSpec, *, enabled: bool, user_defined: bool) -> dict[str, Any]:
    found = detect(spec)
    return {
        "id": spec.id,
        "label": spec.label,
        "kind": spec.kind,
        "bins": list(spec.bins),
        "vendor": spec.vendor,
        "homepage": spec.homepage,
        "install": spec.install,
        "caveat": spec.caveat,
        "confidence": spec.confidence,
        "wraps": sorted(spec.wraps),
        "user_defined": user_defined,
        "enabled": enabled,
        "installed": found.installed,
        "path": found.path,
        "evidence": list(found.evidence),
        "capabilities": (
            sorted(feature.value for profile in spec.profiles if profile.recommended
                   for feature in profile.features)
            if spec.kind == "external" else ["inherits_wrapped_agent"]
        ),
        "runtime_profiles": [runtime_profile_to_dict(profile) for profile in spec.profiles],
    }


async def _overrides(request: Request) -> dict[str, SessionCli]:
    sm = _sm(request)
    async with sm() as db:
        rows = (await db.execute(select(SessionCli))).scalars().all()
    return {r.id: r for r in rows}


@router.get("")
async def list_session_clis(request: Request) -> dict[str, Any]:
    """Catalogue + user rows + detection status, in one payload."""
    overrides = await _overrides(request)
    items: list[dict[str, Any]] = []
    for spec in load_catalogue():
        row = overrides.get(spec.id)
        items.append(
            _serialize(
                spec,
                enabled=bool(row.enabled) if row is not None else True,
                user_defined=False,
            )
        )
    for row in overrides.values():
        if not row.user_defined:
            continue
        items.append(
            _serialize(_spec_from_row(row), enabled=bool(row.enabled), user_defined=True)
        )
    return {"items": items}


@router.get("/discover")
async def discover(request: Request) -> dict[str, Any]:
    """Executable names in agent-CLI install dirs the catalogue lacks.

    Candidates, never auto-enabled. The heuristic cannot tell an agent CLI from
    any other binary that happens to live in `~/.local/bin`, so confirming one
    is a human's job — which is also where the label and argv template it needs
    have to come from.
    """
    known = {b for spec in load_catalogue() for b in spec.bins}
    for row in (await _overrides(request)).values():
        known.update(row.bins or [row.id])
    names = await asyncio.to_thread(discover_unlisted, known)
    return {"candidates": names}


class ToggleIn(BaseModel):
    enabled: bool


@router.patch("/{cli_id}")
async def set_enabled(cli_id: str, body: ToggleIn, request: Request) -> dict[str, Any]:
    """Show/hide an entry in the New Session picker.

    Creates an override row on first use. Absence of a row means "catalogue
    default (enabled)", so a row is only ever written when the user has
    actually expressed something — the table never mirrors the YAML.
    """
    known = {s.id for s in load_catalogue()}
    sm = _sm(request)
    async with sm() as db:
        row = await db.get(SessionCli, cli_id)
        if row is None:
            if cli_id not in known:
                raise HTTPException(status_code=404, detail=f"unknown CLI {cli_id!r}")
            row = SessionCli(id=cli_id, user_defined=False)
            db.add(row)
        row.enabled = body.enabled
        await db.commit()
    return {"id": cli_id, "enabled": body.enabled}


class CustomCliIn(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    label: str | None = None
    kind: str = "external"
    bin: str
    argv: list[str] | None = None
    wraps: list[str] | None = None
    homepage: str | None = None
    caveat: str | None = None


@router.post("")
async def add_custom_cli(body: CustomCliIn, request: Request) -> dict[str, Any]:
    """Register a CLI the catalogue does not know about.

    This is what keeps a stale catalogue a nuisance instead of a wall, and it
    is why guessing at binary names in the YAML is safe to do at all.

    The binary must resolve now. A row for something not installed would put a
    guaranteed-to-fail option in the New Session dialog, and "it was there when
    I added it" is a much better error than a PTY that dies on spawn.
    """
    if body.kind not in {"external", "launcher"}:
        raise HTTPException(status_code=400, detail="kind must be external or launcher")
    if body.id in {s.id for s in load_catalogue()}:
        raise HTTPException(
            status_code=409,
            detail=f"{body.id!r} is already a catalogue entry — edit it there or pick another id",
        )
    spec = CliSpec(
        id=body.id,
        label=body.label or body.id,
        kind=body.kind,
        bins=(body.bin,),
        argv=tuple(body.argv or ["{bin}"]),
    )
    if resolve_binary(spec) is None:
        raise HTTPException(
            status_code=400,
            detail=f"{body.bin!r} not found on PATH or in user install dirs",
        )
    sm = _sm(request)
    async with sm() as db:
        if await db.get(SessionCli, body.id) is not None:
            raise HTTPException(status_code=409, detail=f"{body.id!r} already exists")
        db.add(
            SessionCli(
                id=body.id,
                user_defined=True,
                enabled=True,
                label=body.label or body.id,
                kind=body.kind,
                bins=[body.bin],
                argv=list(body.argv or ["{bin}"]),
                wraps=list(body.wraps or []),
                homepage=body.homepage,
                caveat=body.caveat,
            )
        )
        await db.commit()
    return _serialize(spec, enabled=True, user_defined=True)


@router.delete("/{cli_id}")
async def delete_custom_cli(cli_id: str, request: Request) -> dict[str, Any]:
    """Drop a user row. For a catalogue entry this only clears the override."""
    sm = _sm(request)
    async with sm() as db:
        row = await db.get(SessionCli, cli_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"no user row for {cli_id!r}")
        await db.delete(row)
        await db.commit()
    return {"deleted": cli_id}


__all__ = ["router"]

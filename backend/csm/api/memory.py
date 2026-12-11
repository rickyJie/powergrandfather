"""REST endpoints for the cross-agent memory store.

Curation is manual by design (spec §0.3): CSM does not extract memories
from transcripts, it distributes facts the user vouched for. `/ingest`
is the one import path and it returns CANDIDATES — nothing lands in the
store without a confirm, because an ingest that writes directly would
fan a mis-parsed file out to every agent before anyone saw it.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from csm.api._deps import get_db_sessionmaker
from csm.api._serialize import iso_utc
from csm.models.sync_common import SyncModule
from csm.models.sync_config import SyncConfig
from csm.modules.memory.ingest import MemoryIngest
from csm.modules.memory.store import (
    VALID_KINDS,
    MemoryStore,
    content_hash,
    validate_project_cwd,
)
from csm.modules.sync.sentinels import HASH_SENTINEL_UNSUPPORTED

router = APIRouter(prefix="/api/memory", tags=["memory"])


class CreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    summary: str = Field(..., min_length=1, max_length=1000)
    body: str = Field(..., min_length=1, max_length=200_000)
    kind: str = Field(default="project")
    project_cwd: str | None = Field(default=None, max_length=500)
    share_scope: list[str] = Field(default_factory=list)
    key: str | None = Field(default=None, max_length=64)


class PatchRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    summary: str | None = Field(default=None, min_length=1, max_length=1000)
    body: str | None = Field(default=None, min_length=1, max_length=200_000)
    kind: str | None = None
    project_cwd: str | None = Field(default=None, max_length=500)
    share_scope: list[str] | None = None


class ConfirmRequest(BaseModel):
    agent: str = Field(..., min_length=1, max_length=64)
    project_cwd: str = Field(..., min_length=1, max_length=500)
    origin_refs: list[str] = Field(..., min_length=1)
    share_scope: list[str] = Field(default_factory=list)


def _state_label(row: Any, value: str) -> str:
    if value == content_hash(row):
        return "synced"
    if value.startswith(HASH_SENTINEL_UNSUPPORTED):
        return HASH_SENTINEL_UNSUPPORTED
    return value


def _serialize(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "key": row.key,
        "title": row.title,
        "summary": row.summary,
        "body": row.body,
        "kind": row.kind,
        "project_cwd": row.project_cwd,
        "origin": row.origin,
        "origin_ref": row.origin_ref,
        "share_scope": list(row.share_scope or []),
        # `sync_state` is derived rather than stored: a raw hash means
        # nothing to a UI, and comparing it here is the only place that
        # knows both the stored value and the current content.
        # `UNSUPPORTED` is stored content-bound (`UNSUPPORTED:<hex>`) so a
        # scope change can re-open delivery; the UI only needs the verdict,
        # and a suffixed value would fall through its label map to
        # "pending" — i.e. read as "will arrive shortly", the opposite.
        "sync_state": {
            agent: _state_label(row, value)
            for agent, value in (row.last_synced_hashes or {}).items()
        },
        "archived_at": iso_utc(row.archived_at),
        "created_at": iso_utc(row.created_at),
        "updated_at": iso_utc(row.updated_at),
    }


async def _auto_state(session: Any) -> dict[str, Any]:
    """How (and whether) scheduled delivery is currently configured.

    The panel has a `Sync now` button, so without this it can show a store
    full of `pending` chips and no way to tell whether waiting would ever
    clear them. Mirrors `SyncTickScheduler._should_tick_now`: an interval
    of 0 on every module means the scheduler never fires, which is exactly
    what the Sync tab's Auto-sync switch writes when it is turned off.
    """
    rows = (await session.execute(select(SyncConfig))).scalars().all()
    mine = next(
        (r for r in rows if r.module == SyncModule.MEMORY_STORE.value), None
    )
    cadences = [
        max(1, (r.tick_interval_minutes or 0) or (r.tick_interval_hours or 0) * 60)
        for r in rows
        if r.enabled and ((r.tick_interval_minutes or 0) or (r.tick_interval_hours or 0))
    ]
    # A missing row defaults to enabled — same default the scheduler applies,
    # so a DB that predates the seeding migration reads consistently here.
    enabled = mine.enabled if mine is not None else True
    return {
        "enabled": bool(enabled),
        "interval_minutes": min(cadences) if cadences else 0,
        "scheduled": bool(enabled and cadences),
    }


@router.get("")
async def list_memories(
    project_cwd: str | None = None,
    kind: str | None = None,
    origin: str | None = None,
    include_archived: bool = False,
    sm: async_sessionmaker = Depends(get_db_sessionmaker),
) -> dict[str, Any]:
    async with sm() as session:
        rows = await MemoryStore(session).list(
            project_cwd=project_cwd,
            kind=kind,
            origin=origin,
            include_archived=include_archived,
        )
        return {
            "items": [_serialize(r) for r in rows],
            "auto": await _auto_state(session),
        }


@router.post("", status_code=201)
async def create_memory(
    body: CreateRequest,
    sm: async_sessionmaker = Depends(get_db_sessionmaker),
) -> dict[str, Any]:
    if body.kind not in VALID_KINDS:
        raise HTTPException(422, f"kind must be one of {VALID_KINDS}")
    async with sm() as session:
        try:
            row = await MemoryStore(session).create(
                title=body.title,
                summary=body.summary,
                body=body.body,
                kind=body.kind,
                project_cwd=body.project_cwd,
                share_scope=body.share_scope,
                key=body.key,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        await session.commit()
        return _serialize(row)


@router.patch("/{entry_id}")
async def patch_memory(
    entry_id: int,
    body: PatchRequest,
    sm: async_sessionmaker = Depends(get_db_sessionmaker),
) -> dict[str, Any]:
    async with sm() as session:
        store = MemoryStore(session)
        row = await store.get(entry_id)
        if row is None:
            raise HTTPException(404, "memory entry not found")
        fields = {k: v for k, v in body.model_dump(exclude_unset=True).items()}
        try:
            await store.update(row, **fields)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        await session.commit()
        return _serialize(row)


@router.delete("/{entry_id}")
async def delete_memory(
    entry_id: int,
    request: Request,
    sm: async_sessionmaker = Depends(get_db_sessionmaker),
) -> dict[str, Any]:
    """Archive, then strip it from every agent that holds a copy.

    Not a hard delete: the row still carries `last_synced_hashes`, which
    is the only record of which agents are still holding a copy. Dropping
    it would orphan those copies with nothing left to find them by.

    The strip runs HERE rather than waiting for the scheduled fanout.
    Delivery moved onto the shared sync cadence on 2026-09-23, so "the
    next tick" is hours away — and if Auto-sync is off it never comes,
    which would leave a memory the user deleted readable by every agent
    indefinitely. Deleting is an explicit act; explicit acts don't wait
    on a background timer, the same reason `Sync now` exists.
    """
    async with sm() as session:
        store = MemoryStore(session)
        row = await store.get(entry_id)
        if row is None:
            raise HTTPException(404, "memory entry not found")
        holders = sorted(row.last_synced_hashes or {})
        await store.archive(row)
        await session.commit()
        out = {"ok": True, "archived": _serialize(row)}

    writer = getattr(request.app.state, "memory_writer", None)
    if writer is not None and holders:
        # Best effort: the archive is already durable, so a failure here
        # costs a delayed strip, not a lost delete. The scheduled tick
        # retries it — `last_synced_hashes` still names the holders.
        try:
            out["stripped"] = await writer.push_all(holders)
        except Exception as exc:  # noqa: BLE001
            out["strip_error"] = str(exc)
    return out


@router.post("/sync")
async def sync_now(
    request: Request,
    agent: str | None = Query(default=None),
) -> dict[str, Any]:
    writer = getattr(request.app.state, "memory_writer", None)
    if writer is None:
        raise HTTPException(503, "memory writer not wired")
    results = await writer.push_all([agent] if agent else None)
    return {"results": results}


@router.post("/ingest")
async def ingest_candidates(
    request: Request,
    agent: str = Query(...),
    project_cwd: str = Query(...),
) -> dict[str, Any]:
    """Return importable entries from `agent`'s own store. Writes nothing."""
    registry = getattr(request.app.state, "adapter_registry", None)
    if registry is None or agent not in registry:
        raise HTTPException(404, f"unknown agent {agent!r}")
    # A query param reaches `slug_candidates` unmediated by any schema:
    # `""` resolves the store to `~/.claude/projects/memory/`.
    try:
        project_cwd = validate_project_cwd(project_cwd) or ""
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    sm = request.app.state.sessionmaker
    async with sm() as session:
        ingest = MemoryIngest(session, registry)
        candidates = await ingest.candidates(agent, project_cwd)
    return {"agent": agent, "project_cwd": project_cwd, "candidates": candidates}


@router.post("/ingest/confirm")
async def ingest_confirm(
    request: Request,
    body: ConfirmRequest,
) -> dict[str, Any]:
    registry = getattr(request.app.state, "adapter_registry", None)
    if registry is None or body.agent not in registry:
        raise HTTPException(404, f"unknown agent {body.agent!r}")
    try:
        project_cwd = validate_project_cwd(body.project_cwd) or ""
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    sm = request.app.state.sessionmaker
    async with sm() as session:
        ingest = MemoryIngest(session, registry)
        try:
            created = await ingest.confirm(
                body.agent,
                project_cwd,
                body.origin_refs,
                share_scope=body.share_scope,
            )
        except ValueError as exc:
            # e.g. a source file whose frontmatter blows a length cap.
            raise HTTPException(422, str(exc)) from exc
        await session.commit()
        return {"created": [_serialize(r) for r in created]}

"""MemoryStore — CRUD + key discipline + fanout diffing for `memory_entry`.

Three things here are load-bearing:

1. **`key` is the cross-agent primary key**, and it is also a filename stem
   and a marker id. A key that round-trips badly (spaces, dots, unicode)
   produces a file claude cannot link to from its index and a marker the
   regex in `marker_block.py` will not match again — i.e. a block that can
   never be replaced, only duplicated. `normalise_key` is therefore strict
   and lossy on purpose, and collisions are resolved by suffixing rather
   than by silently overwriting a different fact.

2. **Content hashing excludes everything the agent never sees.** Fanout
   state lives in `last_synced_hashes`; if the hash covered `updated_at`
   or `share_scope`, every unrelated edit would re-push the whole corpus
   to every agent. It covers exactly what gets materialised.

3. **Archived rows are still returned by `entries_for_fanout`** (as
   removals). A row that vanishes from the query cannot be stripped from
   the agent that still holds it — that is how orphan blocks happen.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from csm.models.memory_entry import MemoryEntry
from csm.utils.time import now_utc_naive

KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
VALID_KINDS = ("feedback", "project", "user", "reference")

_SLUG_STRIP = re.compile(r"[^a-z0-9]+")

# Enforced HERE, not only in the API schema. SQLite does not enforce
# `String(200)`, and `/ingest/confirm` builds rows from a file on disk
# rather than from a validated request body — so the API's Pydantic caps
# protected exactly one of the two write paths. A 5000-character title
# reaches claude's `MEMORY.md`, which is loaded in full on every session.
MAX_TITLE = 200
MAX_SUMMARY = 1000
MAX_BODY = 200_000


def validate_project_cwd(raw: str | None) -> str | None:
    """Reject a project path that would not resolve to a project directory.

    `project_cwd` is turned into a directory name by
    `claude_store.slug_candidates`, so its shape is a filesystem decision,
    not a label: `""` slugs to nothing and lands the store in
    `~/.claude/projects/memory/`, and `".."` lands it in `~/.claude/memory`
    — both outside any project, both silently.
    """
    if raw is None:
        return None
    cwd = raw.strip()
    if not cwd:
        raise ValueError("project_cwd must be a non-empty path, or omitted for global")
    if not cwd.startswith("/"):
        raise ValueError(f"project_cwd must be absolute, got {raw!r}")
    if any(part == ".." for part in cwd.split("/")):
        raise ValueError(f"project_cwd must not contain '..', got {raw!r}")
    return cwd.rstrip("/") or "/"


def _check_lengths(*, title: str, summary: str, body: str) -> None:
    for name, value, cap in (
        ("title", title, MAX_TITLE),
        ("summary", summary, MAX_SUMMARY),
        ("body", body, MAX_BODY),
    ):
        if len(value or "") > cap:
            raise ValueError(f"{name} exceeds {cap} characters ({len(value)})")


def normalise_key(raw: str) -> str:
    """Return a filesystem- and marker-safe key derived from `raw`.

    Lossy by design: the key is an identifier, not a display string.
    Raises ValueError when nothing usable survives — an empty key would
    produce the file `csm_.md` and a marker id that matches every other
    empty-keyed block.
    """
    folded = unicodedata.normalize("NFKD", raw or "")
    ascii_only = folded.encode("ascii", "ignore").decode("ascii").lower()
    slug = _SLUG_STRIP.sub("-", ascii_only).strip("-")
    slug = slug[:64].rstrip("-")
    if not slug or not KEY_RE.match(slug):
        raise ValueError(f"cannot derive a usable memory key from {raw!r}")
    return slug


def content_hash(entry: MemoryEntry) -> str:
    """Hash exactly the fields that reach the agent's memory store.

    Deliberately excludes `share_scope`, `last_synced_hashes`, timestamps
    and `origin*`: none of them change a single byte on disk, and folding
    them in would make e.g. adding one agent to one entry's scope look
    like a content change on every other agent.
    """
    payload = json.dumps(
        {
            "key": entry.key,
            "title": entry.title,
            "summary": entry.summary,
            "body": entry.body,
            "kind": entry.kind,
            "project_cwd": entry.project_cwd,
            "archived": entry.archived_at is not None,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class MemoryEntryDTO:
    """What an adapter is handed. No ORM, no session, no sync bookkeeping."""

    key: str
    title: str
    summary: str
    body: str
    kind: str
    project_cwd: str | None
    origin: str = "manual"
    origin_ref: str | None = None

    @classmethod
    def from_row(cls, row: MemoryEntry) -> MemoryEntryDTO:
        return cls(
            key=row.key,
            title=row.title,
            summary=row.summary,
            body=row.body,
            kind=row.kind,
            project_cwd=row.project_cwd,
            origin=row.origin,
            origin_ref=row.origin_ref,
        )


class MemoryStore:
    """CRUD over `memory_entry`. Owns key allocation and fanout diffing."""

    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    # ---- reads -------------------------------------------------------

    async def get_by_key(self, key: str) -> MemoryEntry | None:
        res = await self._s.execute(select(MemoryEntry).where(MemoryEntry.key == key))
        return res.scalar_one_or_none()

    async def get(self, entry_id: int) -> MemoryEntry | None:
        res = await self._s.execute(select(MemoryEntry).where(MemoryEntry.id == entry_id))
        return res.scalar_one_or_none()

    async def list(
        self,
        *,
        project_cwd: str | None = None,
        kind: str | None = None,
        origin: str | None = None,
        include_archived: bool = False,
    ) -> list[MemoryEntry]:
        q = select(MemoryEntry)
        if project_cwd is not None:
            q = q.where(MemoryEntry.project_cwd == project_cwd)
        if kind is not None:
            q = q.where(MemoryEntry.kind == kind)
        if origin is not None:
            q = q.where(MemoryEntry.origin == origin)
        if not include_archived:
            q = q.where(MemoryEntry.archived_at.is_(None))
        q = q.order_by(MemoryEntry.project_cwd, MemoryEntry.key)
        return list((await self._s.execute(q)).scalars())

    async def allocate_key(self, desired: str) -> str:
        """Return a free key derived from `desired`, suffixing on collision.

        Suffixing rather than overwriting: two different facts that happen
        to normalise to the same slug are still two facts, and silently
        merging them loses one.

        A title with no ASCII at all — routine for a user who writes in
        Chinese — falls back to a content-derived key rather than being
        rejected. `normalise_key` stays strict because it is the identity
        primitive; refusing to store the memory is a different and much
        worse answer than giving it an opaque but stable name.
        """
        try:
            base = normalise_key(desired)
        except ValueError:
            digest = hashlib.sha256((desired or "").encode("utf-8")).hexdigest()[:10]
            base = f"mem-{digest}"
        if await self.get_by_key(base) is None:
            return base
        for n in range(2, 100):
            suffix = f"-{n}"
            cand = f"{base[: 64 - len(suffix)].rstrip('-')}{suffix}"
            if await self.get_by_key(cand) is None:
                return cand
        raise ValueError(f"no free key for {desired!r} after 98 attempts")

    # ---- writes ------------------------------------------------------

    async def create(
        self,
        *,
        title: str,
        summary: str,
        body: str,
        kind: str = "project",
        project_cwd: str | None = None,
        origin: str = "manual",
        origin_ref: str | None = None,
        share_scope: list[str] | None = None,
        key: str | None = None,
    ) -> MemoryEntry:
        if kind not in VALID_KINDS:
            raise ValueError(f"kind must be one of {VALID_KINDS}, got {kind!r}")
        _check_lengths(title=title, summary=summary, body=body)
        project_cwd = validate_project_cwd(project_cwd)
        resolved = await self.allocate_key(key or title)
        row = MemoryEntry(
            key=resolved,
            title=title,
            summary=summary,
            body=body,
            kind=kind,
            project_cwd=project_cwd,
            origin=origin,
            origin_ref=origin_ref,
            share_scope=list(share_scope or []),
            last_synced_hashes={},
        )
        self._s.add(row)
        await self._s.flush()
        return row

    async def update(self, row: MemoryEntry, **fields: Any) -> MemoryEntry:
        """Patch mutable fields. `key` is immutable — it is an identity."""
        if "kind" in fields and fields["kind"] not in VALID_KINDS:
            raise ValueError(f"kind must be one of {VALID_KINDS}")
        _check_lengths(
            title=fields.get("title", row.title),
            summary=fields.get("summary", row.summary),
            body=fields.get("body", row.body),
        )
        if "project_cwd" in fields:
            fields = {**fields, "project_cwd": validate_project_cwd(fields["project_cwd"])}
        for name in (
            "title", "summary", "body", "kind", "project_cwd", "share_scope",
        ):
            if name in fields:
                setattr(row, name, fields[name])
        await self._s.flush()
        return row

    async def archive(self, row: MemoryEntry) -> MemoryEntry:
        if row.archived_at is None:
            row.archived_at = now_utc_naive()
            await self._s.flush()
        return row

    # ---- fanout diffing ---------------------------------------------

    async def entries_for_fanout(self, agent: str) -> tuple[list[MemoryEntry], list[MemoryEntry]]:
        """Split this agent's in-scope rows into (live, to_remove).

        `to_remove` is exactly "rows this agent is recorded as holding but
        should not have any more" — archived, or dropped from
        `share_scope`. Dropping an agent from scope must actively strip its
        copy, not just stop updating it, or the agent keeps a fact the user
        believes they revoked.

        Removal keys off the HELD record, never off `archived_at` alone.
        An archived row that is still in someone's `share_scope` matches
        "archived and in scope" on every single tick, so including that as
        a reason re-proposed it forever: each tick rewrote the project's
        store to delete a file that had been gone since the first one.
        The held record is also what `forget_agent` clears, which is what
        makes the sweep converge.
        """
        q = select(MemoryEntry).order_by(MemoryEntry.project_cwd, MemoryEntry.key)
        rows = list((await self._s.execute(q)).scalars())
        live: list[MemoryEntry] = []
        remove: list[MemoryEntry] = []
        for r in rows:
            in_scope = agent in (r.share_scope or [])
            held = agent in (r.last_synced_hashes or {})
            if r.archived_at is None and in_scope:
                live.append(r)
            elif held:
                remove.append(r)
        return live, remove

    @staticmethod
    def needs_push(entry: MemoryEntry, agent: str) -> bool:
        """True when this agent's stored hash doesn't match current content.

        A sentinel value never equals a hex digest, so UNSUPPORTED /
        UNKNOWN / DIVERGED all read as "needs work" here and are filtered
        by the caller, which is the layer that knows what they mean.
        """
        return (entry.last_synced_hashes or {}).get(agent) != content_hash(entry)

    @staticmethod
    def mark_synced(entry: MemoryEntry, agent: str, value: str | None = None) -> None:
        hashes = dict(entry.last_synced_hashes or {})
        hashes[agent] = value if value is not None else content_hash(entry)
        entry.last_synced_hashes = hashes

    @staticmethod
    def forget_agent(entry: MemoryEntry, agent: str) -> None:
        hashes = dict(entry.last_synced_hashes or {})
        hashes.pop(agent, None)
        entry.last_synced_hashes = hashes

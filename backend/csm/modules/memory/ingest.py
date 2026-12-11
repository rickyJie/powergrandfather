"""MemoryIngest — import an agent's OWN memories into the CSM store.

Two-step on purpose. `candidates()` reads and returns; `confirm()` is the
only thing that writes. An ingest that landed rows directly would fan a
mis-parsed file out to every other agent before a human ever saw it, and
the fanout is the part that is hard to take back.

Echo protection lives one layer down, in each adapter's
`read_memory_store()`, which excludes everything CSM owns. That placement
matters: it is the adapter that knows what "owned" means on disk (a
`csm_` filename for claude, a marker fence for codex), and doing the
filtering here would mean re-deriving those conventions in a second
place that can drift from the first.

What is done HERE is the other half of not-duplicating: an entry already
in the store — same key, or an identical body — is reported as
`already_imported` rather than offered again, so re-running ingest after
adding a couple of memories doesn't re-offer everything.
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any

from csm.backends.base import Capability
from csm.modules.memory.store import (
    MAX_SUMMARY,
    MAX_TITLE,
    MemoryStore,
    normalise_key,
)

log = logging.getLogger(__name__)


def _clamp(text: str, cap: int) -> str:
    """Trim an over-long field rather than refusing the whole import.

    These two fields come off a file on disk written by an agent, not off
    a validated request body — nothing bounds them at the source. They are
    also the two that land in claude's `MEMORY.md`, which is loaded in
    full every session, so an unbounded one is paid for on every turn
    forever. Refusing the candidate would be the wrong trade: the fact is
    still worth having, and the user can see and edit what was kept.
    """
    text = text or ""
    return text if len(text) <= cap else text[: cap - 1].rstrip() + "…"


def _body_fingerprint(body: str) -> str:
    """Whitespace-insensitive body hash, for 'is this already imported'.

    Not the same thing as `content_hash`: that one answers "does the
    agent's copy match the store" and must be exact. This one answers "is
    this the same fact I already have", where a reflowed paragraph is not
    a new fact.
    """
    normalised = " ".join((body or "").split())
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


class MemoryIngest:
    def __init__(self, session: Any, adapter_registry: Any) -> None:
        self._s = session
        self._reg = adapter_registry

    async def candidates(self, agent: str, project_cwd: str) -> list[dict[str, Any]]:
        """Read `agent`'s own memories and mark which are new. Writes nothing."""
        if agent not in self._reg:
            return []
        adapter = self._reg.get(agent)
        if Capability.MEMORY_STORE not in adapter.capabilities:
            return []

        try:
            raw = adapter.read_memory_store(project_cwd)
        except NotImplementedError:
            return []
        except Exception as exc:  # noqa: BLE001 — a broken store is not fatal
            log.warning("memory ingest read from %s failed: %s", agent, exc)
            return []

        store = MemoryStore(self._s)
        existing = await store.list(include_archived=True)
        by_key = {r.key: r for r in existing}
        by_body = {_body_fingerprint(r.body): r for r in existing}

        out: list[dict[str, Any]] = []
        for item in raw:
            title = item.get("title") or item.get("origin_ref") or "untitled"
            try:
                proposed = normalise_key(title)
            except ValueError:
                # An unusable title is not a reason to drop the fact; fall
                # back to the source filename, which is always usable.
                try:
                    proposed = normalise_key(item.get("origin_ref") or "")
                except ValueError:
                    continue

            dup = by_key.get(proposed) or by_body.get(_body_fingerprint(item.get("body", "")))
            out.append(
                {
                    "proposed_key": proposed,
                    "title": _clamp(title, MAX_TITLE),
                    "summary": _clamp(item.get("summary", ""), MAX_SUMMARY),
                    "body": item.get("body", ""),
                    "kind": item.get("kind", "project"),
                    "project_cwd": item.get("project_cwd") or project_cwd,
                    "origin_ref": item.get("origin_ref"),
                    "already_imported": dup is not None,
                    "existing_key": dup.key if dup is not None else None,
                }
            )
        return out

    async def confirm(
        self,
        agent: str,
        project_cwd: str,
        origin_refs: list[str],
        *,
        share_scope: list[str] | None = None,
    ) -> list[Any]:
        """Import the named candidates. Skips anything already present.

        Selection is by `origin_ref` (the source filename) rather than by
        index into the previous `candidates()` response: the directory can
        change between the two calls, and an index would then import a
        different file than the one the user ticked.
        """
        wanted = set(origin_refs)
        cands = await self.candidates(agent, project_cwd)
        store = MemoryStore(self._s)

        created: list[Any] = []
        for c in cands:
            if c["origin_ref"] not in wanted or c["already_imported"]:
                continue
            row = await store.create(
                title=c["title"],
                summary=c["summary"] or c["title"],
                body=c["body"],
                kind=c["kind"],
                project_cwd=c["project_cwd"],
                origin=agent,
                origin_ref=c["origin_ref"],
                share_scope=list(share_scope or []),
                key=c["proposed_key"],
            )
            created.append(row)
        return created


__all__ = ["MemoryIngest"]

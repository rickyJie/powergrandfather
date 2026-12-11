"""MemoryWriter — fan CSM-owned memories out to every enrolled agent.

Shape differs from `SyncService` fanout on purpose. A skill or an mcp
server is pushed one resource at a time; a memory store is pushed as a
WHOLE SET, because both adapters materialise it as a single marker block
(plus, for claude, a directory of body files). Handing an adapter one
entry at a time would make each push rewrite the block with only that
entry in it — the last one would win and the rest would vanish.

So the unit of work here is (agent, project) → the full entry set, and
`last_synced_hashes` is updated per entry afterwards.

Scoping:
- claude's store is per-project, so it gets one call per distinct
  `project_cwd`, and entries with `project_cwd IS NULL` are skipped for
  it (it has no global store to put them in).
- codex's store is global, so it gets ONE call with everything and does
  its own grouping.

The adapter decides which of those it is by answering
`memory_store_root(project_cwd)`; the writer never branches on name.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker

from csm.backends.base import Capability
from csm.backends.registry import AdapterRegistry
from csm.models.sync_common import SyncStatus
from csm.modules.memory.store import MemoryEntryDTO, MemoryStore, content_hash
from csm.modules.sync.sentinels import (
    HASH_SENTINEL_UNKNOWN,
    HASH_SENTINEL_UNSUPPORTED,
)

log = logging.getLogger(__name__)


def _unsupported_for(entry: Any) -> str:
    """`UNSUPPORTED` bound to the content it was decided for.

    A bare sentinel loses the question it answered. "This adapter has no
    store for this entry's scope" stops being true the moment the entry is
    given a project, and `project_cwd` is part of the content hash — so
    binding the two means a scope change re-opens delivery without any
    extra bookkeeping. Shaped like `DIVERGED:<hex>`, which does the same.
    """
    return f"{HASH_SENTINEL_UNSUPPORTED}:{content_hash(entry)[:12]}"


def _settled(entry: Any, agent: str) -> bool:
    """True when this agent was already found unable to hold this content."""
    value = (entry.last_synced_hashes or {}).get(agent) or ""
    return value == _unsupported_for(entry)


class MemoryWriter:
    def __init__(
        self,
        sessionmaker: async_sessionmaker,
        adapter_registry: AdapterRegistry,
    ) -> None:
        self._sm = sessionmaker
        self._reg = adapter_registry
        # `last_synced_hashes` is a JSON dict rewritten whole, so two
        # concurrent pushes to DIFFERENT agents read the same dict and the
        # later commit drops the earlier agent's stamp — costing a full
        # no-op rewrite of that agent's store on the next tick. The manual
        # `/api/memory/sync` and the scheduler tick can genuinely overlap
        # (the fanout deliberately runs outside the tick lock), and CSM is
        # single-process by design, so one lock closes it completely.
        self._lock = asyncio.Lock()

    async def push_all(self, agents: list[str] | None = None) -> list[dict[str, Any]]:
        """Materialise the store into every requested agent.

        Returns one result dict per agent. Failures are per-agent and
        never abort the others — partial success is a first-class outcome
        here exactly as it is in SyncService (spec §2 B2).
        """
        targets = agents if agents is not None else self._reg.names()
        async with self._lock:
            results: list[dict[str, Any]] = []
            for agent in targets:
                results.append(await self._push_one(agent))
            return results

    async def _push_one(self, agent: str) -> dict[str, Any]:
        started = time.monotonic()
        base = {"agent": agent, "written": [], "pruned": [], "entries": 0}

        if agent not in self._reg:
            return {**base, "status": SyncStatus.UNSUPPORTED.value,
                    "detail": "adapter not registered"}
        adapter = self._reg.get(agent)
        if Capability.MEMORY_STORE not in adapter.capabilities:
            await self._stamp_all(agent, HASH_SENTINEL_UNSUPPORTED)
            return {**base, "status": SyncStatus.UNSUPPORTED.value,
                    "detail": "adapter lacks MEMORY_STORE"}

        async with self._sm() as session:
            store = MemoryStore(session)
            live, remove = await store.entries_for_fanout(agent)

            # Nothing pending for this agent — skip without touching disk.
            # A tick that finds no work must issue no adapter calls at all;
            # rewriting an identical block every tick would churn mtimes and
            # make codex's git baseline noisy for no reason.
            #
            # `_settled` excludes entries already found undeliverable at
            # their CURRENT content: without it, one global memory in a
            # per-project agent's scope makes every tick look like work
            # forever, which is the churn the sentinel vocabulary exists to
            # prevent. It is keyed to the content hash, so giving that entry
            # a project later makes it eligible again.
            pending = [
                e for e in live
                if MemoryStore.needs_push(e, agent) and not _settled(e, agent)
            ]
            if not pending and not remove:
                return {**base, "status": SyncStatus.OK.value,
                        "detail": "no changes", "entries": len(live)}

            calls, undeliverable = self._plan(adapter, live, remove)

            written: list[str] = []
            pruned: list[str] = []
            try:
                for project_cwd, dtos in calls:
                    res = adapter.write_memory_store(dtos, project_cwd=project_cwd)
                    written.extend(res.get("written") or [])
                    pruned.extend(res.get("pruned") or [])
            except NotImplementedError:
                await self._stamp_all(agent, HASH_SENTINEL_UNSUPPORTED)
                return {**base, "status": SyncStatus.UNSUPPORTED.value,
                        "detail": "write_memory_store not implemented"}
            except Exception as exc:  # noqa: BLE001 — per-agent isolation
                log.warning("memory fanout to %s failed: %s", agent, exc)
                # Only what we tried to deliver is in doubt. Stamping the
                # settled ones UNKNOWN too would force a full rewrite of the
                # corpus on the next tick for a failure that never touched
                # them.
                for e in pending:
                    MemoryStore.mark_synced(e, agent, HASH_SENTINEL_UNKNOWN)
                await session.commit()
                return {**base, "status": SyncStatus.ERROR.value, "detail": str(exc)}

            # Stamp EXACTLY what was delivered. The two sets used to differ:
            # `_plan`'s predecessor silently dropped global entries and
            # storeless projects while the success path stamped the whole
            # live set, so the UI reported `synced` for a file that was
            # never written.
            undeliverable_ids = {id(e) for e in undeliverable}
            for e in live:
                if id(e) in undeliverable_ids:
                    MemoryStore.mark_synced(e, agent, _unsupported_for(e))
                else:
                    MemoryStore.mark_synced(e, agent)
            # Removals are forgotten, not stamped: keeping a hash for an
            # entry this agent no longer holds would make it reappear in
            # `entries_for_fanout` as a removal forever. Safe because
            # `_plan` issues a call for every project that had a removal.
            for e in remove:
                MemoryStore.forget_agent(e, agent)
            await session.commit()

        return {
            "agent": agent,
            "status": SyncStatus.OK.value,
            "written": written,
            "pruned": pruned,
            "entries": len(live) - len(undeliverable),
            "skipped": len(undeliverable),
            "removed": len(remove),
            "duration_ms": int((time.monotonic() - started) * 1000),
        }

    @staticmethod
    def _plan(
        adapter: Any, live: list[Any], remove: list[Any],
    ) -> tuple[list[tuple[str | None, list[Any]]], list[Any]]:
        """Return (adapter calls, live entries this adapter cannot hold).

        Probes `memory_store_root(None)`: an adapter that answers with a
        path has ONE global store and gets everything at once; one that
        answers None is per-project and gets a call per project. This is
        the capability question asked structurally rather than by name.

        Two rules that are not obvious and that each cost a bug:

        1. **A project with only REMOVALS still gets a call** — with an
           empty entry list. Pruning happens inside `write_memory_store`
           while rewriting a project's store, so a project whose last live
           entry was archived was never revisited, and its files stayed on
           disk forever while `forget_agent` erased the only record that
           they were there.
        2. **An empty call list is a valid plan**, not an error. Returning
           None for "nothing to write" made an agent that merely had no
           per-project entries left get stamped UNSUPPORTED wholesale, and
           since that stamp never matches a content hash, every subsequent
           tick repeated it.
        """
        if adapter.memory_store_root(None) is not None:
            # One global store: the whole live set is rewritten each time,
            # so removals need no separate call.
            return [(None, [MemoryEntryDTO.from_row(e) for e in live])], []

        by_project: dict[str, list[Any]] = {}
        for e in live:
            if e.project_cwd is None:
                continue
            by_project.setdefault(e.project_cwd, []).append(e)

        # Projects that need rewriting = those with live entries, plus those
        # that only have something to strip.
        scopes = set(by_project) | {e.project_cwd for e in remove if e.project_cwd}

        calls: list[tuple[str | None, list[Any]]] = []
        reachable: set[str] = set()
        for cwd in sorted(scopes):
            if adapter.memory_store_root(cwd) is None:
                continue
            reachable.add(cwd)
            calls.append(
                (cwd, [MemoryEntryDTO.from_row(e) for e in by_project.get(cwd, [])])
            )

        # A global fact has nowhere to live in a per-project store, and a
        # project the adapter exposes no root for is equally out of reach.
        undeliverable = [
            e for e in live
            if e.project_cwd is None or e.project_cwd not in reachable
        ]
        return calls, undeliverable

    async def _stamp_all(self, agent: str, sentinel: str) -> None:
        """Record a sentinel so the next tick doesn't retry a dead end."""
        async with self._sm() as session:
            store = MemoryStore(session)
            for row in await store.list():
                if agent in (row.share_scope or []):
                    MemoryStore.mark_synced(row, agent, sentinel)
            await session.commit()


__all__ = ["MemoryWriter"]

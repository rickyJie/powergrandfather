"""Materialise the CSM memory store into codex's `memories/` layout.

Layout under `<codex_home>/memories/`:

    MEMORY.md           grep-able registry; CSM owns ONE marker block
                        inside it, bodies inline, grouped by project
    memory_summary.md   inlined into EVERY prompt; CSM owns one
                        fixed-size route block and nothing more

Verified against the live CLI (spec §0.2): codex injects the layout into
its developer prompt as

    - <root>/memories/memory_summary.md (already provided below; do NOT open again)
    - <root>/memories/MEMORY.md (searchable registry; primary file to query)

and then shells out to `rg` against MEMORY.md on demand. A probe written
straight into MEMORY.md was retrieved by a bare question with no path
hint, and the answer came back carrying a `memory_citation` pointing at
those exact lines.

Three consequences that are easy to get wrong:

1. **Bodies go inline in MEMORY.md.** Grep returns matching lines with
   context, not the file, so inlining is free at retrieval time. Splitting
   bodies into sibling files would cost codex a second hop for every fact.

2. **`memory_summary.md` must never grow with the corpus.** It is in the
   prompt on every turn. That is the always-loaded budget this whole
   subsystem exists to protect, so the block there is a route, not an
   index — see `render_codex_summary_route`.

3. **CSM never runs git here, even though `memories/` is a git repo.**
   Codex re-initialises its own baseline on start and commits on its own
   schedule; a CSM commit would race that for nothing. Writing plain
   files is sufficient — observed: codex picked CSM-written files into
   its next baseline commit by itself.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from csm.backends.base import MarkerSyntax
from csm.modules.memory.render import (
    MARKER_ID,
    render_codex_registry,
    render_codex_summary_route,
)
from csm.modules.sync.atomic_write import atomic_write_with_hash_guard
from csm.modules.sync.marker_block import (
    remove_marker_block,
    replace_or_append_marker_block,
)

STORE_DIRNAME = "memories"
REGISTRY_NAME = "MEMORY.md"
SUMMARY_NAME = "memory_summary.md"

# Skeleton written when the store does not exist yet. Deliberately minimal
# and non-authoritative: codex owns everything outside our fence, and
# pre-filling sections it would have written itself invites a conflict.
_SUMMARY_SKELETON = "# Memory Summary\n\n## What's in Memory\n"
_REGISTRY_SKELETON = "# Memory\n"

# The summary is inlined into every prompt. A CSM block larger than this
# means somebody started putting entries where a route belongs, which is
# the regression spec §9.4 forbids. Cheap to assert, expensive to miss.
SUMMARY_BLOCK_MAX_BYTES = 1024


def store_root(codex_home: Path) -> Path:
    return codex_home / STORE_DIRNAME


def write_store(
    codex_home: Path,
    entries: list[Any],
    *,
    syntax: MarkerSyntax,
) -> dict[str, Any]:
    """Write every CSM entry into codex's global registry. Idempotent.

    `project_cwd` is not a parameter: codex's store is global, and the
    per-project split is a section heading inside the registry rather than
    a separate location. Callers hand over the whole corpus.
    """
    root = store_root(codex_home)
    written: list[str] = []

    if not entries and not root.is_dir():
        # Nothing to remove from a store that was never created; don't
        # fabricate one on an empty push.
        return {"written": [], "pruned": [], "root": None}

    root.mkdir(parents=True, exist_ok=True)

    registry = root / REGISTRY_NAME
    original = registry.read_text(encoding="utf-8") if registry.is_file() else _REGISTRY_SKELETON
    updated = (
        replace_or_append_marker_block(
            original, syntax, MARKER_ID, render_codex_registry(entries),
        )
        if entries
        else remove_marker_block(original, syntax, MARKER_ID)
    )
    if updated != original or not registry.is_file():
        atomic_write_with_hash_guard(registry, updated.encode("utf-8"))
        written.append(REGISTRY_NAME)

    summary = root / SUMMARY_NAME
    s_original = summary.read_text(encoding="utf-8") if summary.is_file() else _SUMMARY_SKELETON
    route = render_codex_summary_route(entries)
    if len(route.encode("utf-8")) > SUMMARY_BLOCK_MAX_BYTES:
        raise ValueError(
            f"memory_summary route block is {len(route.encode('utf-8'))}B, "
            f"over the {SUMMARY_BLOCK_MAX_BYTES}B cap — this file is inlined "
            "into every prompt; put content in MEMORY.md, not here"
        )
    s_updated = (
        replace_or_append_marker_block(s_original, syntax, MARKER_ID, route)
        if entries
        else remove_marker_block(s_original, syntax, MARKER_ID)
    )
    if s_updated != s_original or not summary.is_file():
        atomic_write_with_hash_guard(summary, s_updated.encode("utf-8"))
        written.append(SUMMARY_NAME)

    return {"written": written, "pruned": [], "root": str(root)}


def read_store(codex_home: Path) -> list[dict[str, Any]]:
    """Codex's own memories — NOT implemented, and that is a decision.

    Everything outside the CSM fence in `MEMORY.md` is produced by codex's
    consolidation agent, whose output format we have no real sample of:
    on this machine the pipeline has never completed a run (`stage1_outputs`
    stayed at 0, `memory_consolidate_global` errored). Parsing a format we
    have only inferred would silently ingest garbage and fan it out to
    claude, which is worse than ingesting nothing.

    Returns [] rather than raising so the ingest path can enumerate every
    adapter uniformly. Revisit once codex has actually written a registry
    — see spec §8, "codex → CSM not in this期".
    """
    return []


__all__ = [
    "STORE_DIRNAME",
    "REGISTRY_NAME",
    "SUMMARY_NAME",
    "SUMMARY_BLOCK_MAX_BYTES",
    "store_root",
    "write_store",
    "read_store",
]

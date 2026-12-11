"""Materialise the CSM memory store into claude's per-project layout.

Layout produced under `<claude_home>/projects/<slug>/memory/`:

    csm_<key>.md    one fact each, frontmatter + body
    MEMORY.md       claude's own index, with ONE CSM-owned marker block
                    appended; every line claude wrote stays untouched

Two things that look like details and are not:

1. **The project slug is resolved by probing, never by computing.**
   Claude's cwd encoding is not injective — `sample_pipeline` becomes
   `sample-pipeline` while `MyPipeline_auto` keeps its underscore, and a
   single `~/.claude/projects` can hold both `...MyPipeline-auto`
   and `...MyPipeline_auto`. Computing one answer and trusting it
   would write project A's memories into project B's directory. We try
   the candidates and prefer a directory that already exists.

2. **Pruning is scoped to `csm_*.md`.** Anything else in that directory
   is claude's own memory, and deleting "everything not in the new set"
   would eat it.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from csm.backends.base import MarkerSyntax
from csm.modules.memory.render import (
    MARKER_ID,
    body_filename,
    is_csm_body_file,
    parse_claude_body,
    render_claude_body,
    render_claude_index,
)
from csm.modules.sync.atomic_write import atomic_write_with_hash_guard
from csm.modules.sync.marker_block import (
    remove_marker_block,
    replace_or_append_marker_block,
)

log = logging.getLogger(__name__)

INDEX_NAME = "MEMORY.md"


def slug_candidates(project_cwd: str) -> list[str]:
    """Candidate directory names for `project_cwd`, best guess first.

    Claude replaces `/` with `-`; whether `_` is also replaced is version
    and path dependent (both forms observed side by side on this machine),
    so both are offered rather than guessed at.
    """
    cwd = (project_cwd or "").rstrip("/")
    naive = cwd.replace("/", "-")
    out = [naive]
    underscored = naive.replace("_", "-")
    if underscored != naive:
        out.append(underscored)
    return out


def resolve_memory_dir(
    projects_root: Path, project_cwd: str, *, create: bool = False,
) -> Path | None:
    """Locate `<projects>/<slug>/memory` for `project_cwd`.

    Prefers an existing directory over a computed one. Returns None when
    nothing exists and `create` is False — the caller decides whether an
    absent project is an error or simply a project claude has not opened.
    """
    cands = slug_candidates(project_cwd)
    for slug in cands:
        d = projects_root / slug
        if d.is_dir():
            return d / "memory"
    if not create:
        return None
    return projects_root / cands[0] / "memory"


def write_store(
    projects_root: Path,
    entries: list[Any],
    *,
    project_cwd: str | None,
    syntax: MarkerSyntax,
) -> dict[str, Any]:
    """Write `entries` into claude's store for `project_cwd`. Idempotent."""
    if project_cwd is None:
        raise ValueError("claude memory store is per-project; project_cwd required")

    mem_dir = resolve_memory_dir(projects_root, project_cwd, create=bool(entries))
    if mem_dir is None:
        # Nothing to remove from a store that was never created.
        return {"written": [], "pruned": [], "root": None}
    mem_dir.mkdir(parents=True, exist_ok=True)

    written: list[str] = []
    wanted = {body_filename(d.key) for d in entries}

    for dto in entries:
        fn = body_filename(dto.key)
        atomic_write_with_hash_guard(
            mem_dir / fn, render_claude_body(dto).encode("utf-8"),
        )
        written.append(fn)

    # Prune only files we own. Claude's own memories share this directory.
    pruned: list[str] = []
    for p in sorted(mem_dir.iterdir()):
        if p.is_file() and is_csm_body_file(p.name) and p.name not in wanted:
            p.unlink()
            pruned.append(p.name)

    index = mem_dir / INDEX_NAME
    original = index.read_text(encoding="utf-8") if index.is_file() else ""
    if entries:
        updated = replace_or_append_marker_block(
            original, syntax, MARKER_ID, render_claude_index(entries),
        )
    else:
        updated = remove_marker_block(original, syntax, MARKER_ID)
    if updated != original:
        # An empty index that never existed stays absent: creating a bare
        # MEMORY.md in a project claude has not indexed yet would be us
        # inventing state on its behalf.
        if updated.strip() or index.is_file():
            atomic_write_with_hash_guard(index, updated.encode("utf-8"))
            written.append(INDEX_NAME)

    return {"written": written, "pruned": pruned, "root": str(mem_dir)}


def read_store(
    projects_root: Path, project_cwd: str | None,
) -> list[dict[str, Any]]:
    """Read claude's OWN memories (never CSM's) for ingest.

    The `csm_` prefix filter is the echo-loop defence: a fact CSM pushed
    must not come back looking like a fact claude discovered, or it will
    be re-ingested and re-fanned-out forever (spec §5).
    """
    if project_cwd is None:
        return []
    mem_dir = resolve_memory_dir(projects_root, project_cwd)
    if mem_dir is None or not mem_dir.is_dir():
        return []

    out: list[dict[str, Any]] = []
    for p in sorted(mem_dir.iterdir()):
        if not p.is_file() or p.suffix != ".md":
            continue
        if p.name == INDEX_NAME or is_csm_body_file(p.name):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            # A stray non-UTF-8 file in the memory dir must cost you that
            # one file, not the whole ingest. Catching only OSError let a
            # single binary blob abort a 30-entry import.
            log.warning("skipping unreadable memory file %s", p.name)
            continue
        parsed = parse_claude_body(text, fallback_key=p.stem)
        if parsed is None:
            continue
        out.append({**parsed, "origin_ref": p.name, "project_cwd": project_cwd})
    return out


__all__ = ["slug_candidates", "resolve_memory_dir", "write_store", "read_store"]

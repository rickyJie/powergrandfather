"""Rendering / parsing for the two native memory-store shapes.

The shapes are NOT interchangeable, and neither is arbitrary — each was
read off the CLI's own behaviour (spec §0):

- **claude** stores one fact per file with YAML frontmatter, and loads
  `MEMORY.md` — an index of one-line hooks — into context every session.
  The `description` frontmatter field is what its recall matches on, so a
  body file without it is written but never retrieved.

- **codex** inlines `memory_summary.md` into the prompt and treats
  `MEMORY.md` as a *grep-able registry*: it shells out to `rg` against it
  on demand. Bodies therefore belong INSIDE the registry — grep returns
  matching lines with context rather than the whole file, so inlining
  costs nothing at retrieval time and saves a hop. Splitting codex bodies
  into separate files would make it read twice for one fact.

The one rule both shapes share: CSM owns a marker fence and nothing else.
"""
from __future__ import annotations

import re
from typing import Any

MARKER_ID = "csm-memory"

_FM_RE = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.DOTALL)


def body_filename(key: str) -> str:
    """`csm_<key>.md` — the prefix IS the ownership marker for claude.

    Ingest excludes this prefix, which is how a fact CSM pushed does not
    come back as a fact claude discovered (spec §5). Renaming this scheme
    breaks echo protection silently.
    """
    return f"csm_{key}.md"


def is_csm_body_file(name: str) -> bool:
    return name.startswith("csm_") and name.endswith(".md")


def render_claude_body(dto: Any) -> str:
    """One claude memory file: frontmatter + body.

    `description` is mandatory in practice — it is the field claude's
    recall ranks on. We emit `summary` there rather than a truncated body
    because the summary was written to be a retrieval hook.
    """
    kind = dto.kind or "project"
    return (
        "---\n"
        f"name: {dto.title}\n"
        f"description: {_one_line(dto.summary)}\n"
        "metadata:\n"
        f"  type: {kind}\n"
        "  source: csm\n"
        "---\n\n"
        f"{dto.body.rstrip()}\n"
    )


def parse_claude_body(text: str, *, fallback_key: str) -> dict[str, str] | None:
    """Parse a claude memory file into ingest fields. None if unparseable.

    Deliberately a small hand-rolled reader rather than a YAML parse: the
    frontmatter here is a flat 3-key block written by an agent, and a
    strict YAML loader would reject files that are perfectly usable (tabs,
    unquoted colons in a description, a stray trailing space).
    """
    m = _FM_RE.match(text)
    if not m:
        return None
    head, body = m.group(1), m.group(2)
    fields: dict[str, str] = {}
    for line in head.splitlines():
        if line.startswith((" ", "\t")):
            stripped = line.strip()
            if stripped.startswith("type:"):
                fields["type"] = stripped.split(":", 1)[1].strip()
            continue
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        fields[k.strip()] = v.strip()
    title = fields.get("name") or fallback_key
    summary = fields.get("description") or _one_line(body)[:200]
    kind = fields.get("type") or "project"
    return {
        "title": title,
        "summary": summary,
        "kind": kind if kind in ("feedback", "project", "user", "reference") else "project",
        "body": body.strip(),
    }


def render_claude_index(dtos: list[Any]) -> str:
    """The CSM-owned region of claude's `MEMORY.md`.

    Matches the surrounding convention (`- [Title](file.md) — hook`) so the
    block reads as part of the same list rather than a foreign appendix.
    """
    if not dtos:
        return "<!-- (no CSM-synced memories) -->"
    lines = [
        f"- [{_defuse_fences(_one_line(d.title))}]({body_filename(d.key)}) "
        f"— {_defuse_fences(_one_line(d.summary))}"
        for d in sorted(dtos, key=lambda d: d.key)
    ]
    return "\n".join(lines)


def render_codex_registry(dtos: list[Any]) -> str:
    """The CSM-owned region of codex's `memories/MEMORY.md`.

    Grouped by project because codex's store is global: without the
    grouping a fact from one repo answers a question asked in another.
    Bodies are inline — see module docstring.
    """
    if not dtos:
        return "<!-- (no CSM-synced memories) -->"
    by_project: dict[str, list[Any]] = {}
    for d in sorted(dtos, key=lambda d: (d.project_cwd or "", d.key)):
        by_project.setdefault(d.project_cwd or "(global)", []).append(d)

    out: list[str] = []
    for project, items in by_project.items():
        out.append(f"## Project: {project}")
        out.append("")
        for d in items:
            out.append(f"### {_defuse_fences(_one_line(d.title))}")
            out.append(f"_{_defuse_fences(_one_line(d.summary))}_")
            out.append("")
            out.append(_defuse_fences(d.body.rstrip()))
            out.append("")
    return "\n".join(out).rstrip()


def render_codex_summary_route(dtos: list[Any]) -> str:
    """The CSM-owned region of codex's `memory_summary.md`.

    This file is inlined into EVERY prompt, so this block must stay a
    fixed-size route and never grow with the corpus. Putting entry bodies
    (or even the index) here is the regression that spec §9.4 forbids: it
    is exactly the "AGENTS.md keeps growing" problem the whole design
    exists to avoid. Project names are counted, not listed, for the same
    reason.
    """
    if not dtos:
        return "<!-- (no CSM-synced memories) -->"
    projects = {d.project_cwd for d in dtos if d.project_cwd}
    return (
        f"- CSM-synced long-term memories: {len(dtos)} entries "
        f"across {len(projects)} project(s). "
        "Query `MEMORY.md` (section `Project: <repo root>`) before acting "
        "on project conventions, releases, syncs or destructive steps."
    )


def _one_line(text: str) -> str:
    """Collapse to a single line — a newline would break the index format."""
    return " ".join((text or "").split())


_FENCE_LIKE = re.compile(r"(<!--\s*)csm:(start|end)\b")


def _defuse_fences(text: str) -> str:
    """Escape anything inside a block that could pass for its own fence.

    `replace_or_append_marker_block` finds the END of a block by matching
    the first close fence after the open one. A body that itself contains
    that line therefore terminates the block early, and everything after it
    is left OUTSIDE the fence — where the next write neither replaces nor
    removes it. Measured on three identical writes of one such entry:
    213 → 282 → 351 bytes, growing forever and breaking the adapter
    idempotency contract.

    This is not a hypothetical in a repo whose memories are largely *about*
    CSM's own marker format. Escaping the colon is enough to stop the match
    and leaves the line legible; re-escaping is a no-op, so the transform is
    idempotent like everything else on this path.
    """
    return _FENCE_LIKE.sub(r"\1csm\\:\2", text or "")


__all__ = [
    "MARKER_ID",
    "body_filename",
    "is_csm_body_file",
    "render_claude_body",
    "parse_claude_body",
    "render_claude_index",
    "render_codex_registry",
    "render_codex_summary_route",
]

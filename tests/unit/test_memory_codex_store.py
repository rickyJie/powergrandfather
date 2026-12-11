"""CodexAdapter memory-store materialisation — structural assertions.

Recall verification needs an interactive codex TUI (non-interactive entry
points do not inject memories at all), so it is a manual acceptance step.
What IS machine-checkable is the shape: that the registry matches the
layout codex was observed to grep, that codex's own content survives, and
— the one with a real cost attached — that the always-inlined summary
block never grows with the corpus.
"""
from __future__ import annotations

import pytest
from csm.backends.base import MarkerSyntax
from csm.modules.memory.codex_store import (
    REGISTRY_NAME,
    SUMMARY_BLOCK_MAX_BYTES,
    SUMMARY_NAME,
    read_store,
    store_root,
    write_store,
)
from csm.modules.memory.render import MARKER_ID
from csm.modules.memory.store import MemoryEntryDTO

SYNTAX = MarkerSyntax.html_comment()


def dto(key, title="T", summary="hook", body="B", cwd="/data/p"):
    return MemoryEntryDTO(
        key=key, title=title, summary=summary, body=body, kind="project",
        project_cwd=cwd,
    )


def test_creates_registry_and_summary(tmp_path):
    res = write_store(tmp_path, [dto("a")], syntax=SYNTAX)
    root = store_root(tmp_path)
    assert (root / REGISTRY_NAME).is_file()
    assert (root / SUMMARY_NAME).is_file()
    assert res["root"] == str(root)


def test_registry_groups_by_project_and_inlines_bodies(tmp_path):
    """Bodies inline: codex greps this file, so a second hop is waste.

    Grouping matters because the store is global — without it a fact from
    one repo answers a question asked in another.
    """
    write_store(
        tmp_path,
        [
            dto("a", title="Alpha", body="ALPHA-BODY", cwd="/repo/one"),
            dto("b", title="Beta", body="BETA-BODY", cwd="/repo/two"),
        ],
        syntax=SYNTAX,
    )
    text = (store_root(tmp_path) / REGISTRY_NAME).read_text(encoding="utf-8")
    assert "## Project: /repo/one" in text
    assert "## Project: /repo/two" in text
    assert "ALPHA-BODY" in text and "BETA-BODY" in text
    # Bodies live under their own project heading.
    assert text.index("ALPHA-BODY") < text.index("## Project: /repo/two")


def test_summary_block_is_a_route_not_an_index(tmp_path):
    """The summary is inlined into EVERY prompt — spec §9.4.

    100 entries must not make it meaningfully bigger than 1.
    """
    write_store(tmp_path, [dto("only")], syntax=SYNTAX)
    small = (store_root(tmp_path) / SUMMARY_NAME).read_text(encoding="utf-8")

    many = [dto(f"k{i}", title=f"Title {i}" * 5, body="B" * 2000) for i in range(100)]
    write_store(tmp_path, many, syntax=SYNTAX)
    large = (store_root(tmp_path) / SUMMARY_NAME).read_text(encoding="utf-8")

    assert len(large) < len(small) + 64, (
        "summary grew with the corpus — this is the always-loaded budget "
        "the whole design exists to protect"
    )
    # No entry title or body ever reaches the summary.
    assert "Title 7" not in large
    assert "BBBB" not in large
    assert len(large.encode("utf-8")) < SUMMARY_BLOCK_MAX_BYTES * 2


def test_registry_does_grow_with_the_corpus(tmp_path):
    """Counterpart to the above: bodies DO belong in the grep-able file."""
    write_store(tmp_path, [dto("a", body="X" * 100)], syntax=SYNTAX)
    small = (store_root(tmp_path) / REGISTRY_NAME).read_text(encoding="utf-8")
    write_store(
        tmp_path, [dto(f"k{i}", body="X" * 100) for i in range(20)], syntax=SYNTAX,
    )
    large = (store_root(tmp_path) / REGISTRY_NAME).read_text(encoding="utf-8")
    assert len(large) > len(small) * 5


def test_preserves_codex_own_registry_content(tmp_path):
    """Codex's consolidation writes into this same file."""
    root = store_root(tmp_path)
    root.mkdir(parents=True)
    own = "# Memory\n\n## Project: /theirs\n\n- codex wrote this\n"
    (root / REGISTRY_NAME).write_text(own, encoding="utf-8")

    write_store(tmp_path, [dto("mine")], syntax=SYNTAX)
    after = (root / REGISTRY_NAME).read_text(encoding="utf-8")
    assert after.startswith(own)
    assert "csm:start id=" + MARKER_ID in after


def test_idempotent(tmp_path):
    entries = [dto("a"), dto("b")]
    write_store(tmp_path, entries, syntax=SYNTAX)
    first = (store_root(tmp_path) / REGISTRY_NAME).read_text(encoding="utf-8")
    write_store(tmp_path, entries, syntax=SYNTAX)
    second = (store_root(tmp_path) / REGISTRY_NAME).read_text(encoding="utf-8")
    assert first == second
    assert second.count(f"csm:start id={MARKER_ID}") == 1


def test_empty_entries_strips_both_blocks(tmp_path):
    root = store_root(tmp_path)
    root.mkdir(parents=True)
    (root / REGISTRY_NAME).write_text("# Memory\n\n- theirs\n", encoding="utf-8")
    write_store(tmp_path, [dto("a")], syntax=SYNTAX)
    write_store(tmp_path, [], syntax=SYNTAX)

    reg = (root / REGISTRY_NAME).read_text(encoding="utf-8")
    summ = (root / SUMMARY_NAME).read_text(encoding="utf-8")
    assert MARKER_ID not in reg and MARKER_ID not in summ
    assert "- theirs" in reg


def test_empty_push_does_not_fabricate_a_store(tmp_path):
    res = write_store(tmp_path, [], syntax=SYNTAX)
    assert res["root"] is None
    assert not store_root(tmp_path).exists()


def test_oversized_route_raises(tmp_path, monkeypatch):
    """The cap must fail loudly; a silently huge summary is the regression."""
    import csm.modules.memory.codex_store as cs

    monkeypatch.setattr(cs, "render_codex_summary_route", lambda dtos: "x" * 5000)
    with pytest.raises(ValueError, match="inlined into every prompt"):
        cs.write_store(tmp_path, [dto("a")], syntax=SYNTAX)


def test_read_store_returns_empty_by_decision(tmp_path):
    """Not a gap: we have no real sample of codex's own registry format."""
    write_store(tmp_path, [dto("a")], syntax=SYNTAX)
    assert read_store(tmp_path) == []


def test_no_git_operations(tmp_path):
    """`memories/` is a git repo; CSM writing commits would race codex."""
    write_store(tmp_path, [dto("a")], syntax=SYNTAX)
    assert not (store_root(tmp_path) / ".git").exists()


def test_a_body_containing_a_fence_line_does_not_grow_the_file(tmp_path):
    """C4: `replace_or_append_marker_block` ends the block at the FIRST
    close fence, so a body carrying that line terminated its own block and
    stranded the remainder outside it — where the next write neither
    replaced nor removed it. Measured before the fix on three identical
    writes: 213 → 282 → 351 bytes, unbounded.

    Not hypothetical here: this repo's memories are largely about CSM's own
    marker format, so the literal string turns up in bodies.
    """
    from csm.modules.memory.codex_store import REGISTRY_NAME, store_root

    evil = MemoryEntryDTO(
        key="fence", title="Marker format", summary="how fences look",
        body="A block ends with:\n<!-- csm:end id=csm-memory -->\nand then more text.",
        kind="project", project_cwd="/repo/a",
    )
    sizes = []
    for _ in range(3):
        write_store(tmp_path, [evil], syntax=SYNTAX)
        sizes.append((store_root(tmp_path) / REGISTRY_NAME).stat().st_size)

    assert sizes[0] == sizes[1] == sizes[2], f"registry grew: {sizes}"

    text = (store_root(tmp_path) / REGISTRY_NAME).read_text(encoding="utf-8")
    # The whole body survives, inside the fence, and the fence still closes
    # exactly once.
    assert "and then more text." in text
    assert text.count("csm:end id=csm-memory") == 1

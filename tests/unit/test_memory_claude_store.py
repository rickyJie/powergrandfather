"""ClaudeAdapter memory-store materialisation.

The load-bearing assertions here are the destructive ones: claude's own
memories share this directory and this index file, and the failure mode
for getting it wrong is silent data loss the user only notices weeks
later when a memory they wrote is gone.
"""
from __future__ import annotations

import pytest
from csm.backends.base import MarkerSyntax
from csm.modules.memory.claude_store import (
    read_store,
    resolve_memory_dir,
    slug_candidates,
    write_store,
)
from csm.modules.memory.render import MARKER_ID
from csm.modules.memory.store import MemoryEntryDTO

SYNTAX = MarkerSyntax.html_comment()


def dto(key, title="T", summary="hook", body="B", kind="project", cwd="/data/p"):
    return MemoryEntryDTO(
        key=key, title=title, summary=summary, body=body, kind=kind, project_cwd=cwd,
    )


# ---- slug resolution ------------------------------------------------

def test_slug_candidates_offers_both_underscore_forms():
    """`_` handling is not injective; both forms can exist on disk."""
    got = slug_candidates("/data/projects/auto/MyPipeline_auto")
    assert got[0] == "-data-projects-auto-MyPipeline_auto"
    assert "-data-projects-auto-MyPipeline-auto" in got


def test_resolve_prefers_existing_dir_over_computed(tmp_path):
    """Writing project A's memories into project B's dir is the bug this stops."""
    projects = tmp_path / "projects"
    # Only the underscore-collapsed variant exists on disk.
    existing = projects / "-data-x-my-repo"
    existing.mkdir(parents=True)
    got = resolve_memory_dir(projects, "/data/x/my_repo")
    assert got == existing / "memory"


def test_resolve_returns_none_for_unknown_project(tmp_path):
    assert resolve_memory_dir(tmp_path / "projects", "/never/opened") is None


# ---- write ----------------------------------------------------------

def test_write_creates_bodies_and_index(tmp_path):
    projects = tmp_path / "projects"
    res = write_store(
        projects, [dto("alpha"), dto("beta")], project_cwd="/data/p", syntax=SYNTAX,
    )
    mem = projects / "-data-p" / "memory"
    assert (mem / "csm_alpha.md").is_file()
    assert (mem / "csm_beta.md").is_file()
    idx = (mem / "MEMORY.md").read_text(encoding="utf-8")
    assert f"csm:start id={MARKER_ID}" in idx
    assert "](csm_alpha.md)" in idx
    assert "MEMORY.md" in res["written"]


def test_body_carries_description_frontmatter(tmp_path):
    """`description` is what claude's recall ranks on; without it the file
    is written but never retrieved."""
    projects = tmp_path / "projects"
    write_store(projects, [dto("k", summary="the retrieval hook")],
                project_cwd="/data/p", syntax=SYNTAX)
    text = (projects / "-data-p" / "memory" / "csm_k.md").read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "description: the retrieval hook" in text


def test_write_preserves_claude_own_index_lines_byte_for_byte(tmp_path):
    """The #1 destructive failure: eating memories claude wrote itself."""
    projects = tmp_path / "projects"
    mem = projects / "-data-p" / "memory"
    mem.mkdir(parents=True)
    own = (
        "- [Claude's own memory](their_file.md) — written by the agent\n"
        "- [Another one](second.md) — also theirs\n"
    )
    (mem / "MEMORY.md").write_text(own, encoding="utf-8")

    write_store(projects, [dto("mine")], project_cwd="/data/p", syntax=SYNTAX)
    after = (mem / "MEMORY.md").read_text(encoding="utf-8")
    assert after.startswith(own)
    assert "](csm_mine.md)" in after


def test_write_never_deletes_files_it_does_not_own(tmp_path):
    projects = tmp_path / "projects"
    mem = projects / "-data-p" / "memory"
    mem.mkdir(parents=True)
    (mem / "their_memory.md").write_text("theirs", encoding="utf-8")

    write_store(projects, [dto("mine")], project_cwd="/data/p", syntax=SYNTAX)
    write_store(projects, [], project_cwd="/data/p", syntax=SYNTAX)

    assert (mem / "their_memory.md").read_text(encoding="utf-8") == "theirs"
    assert not (mem / "csm_mine.md").exists()


def test_write_is_idempotent(tmp_path):
    """Adapter idempotency contract: second identical call changes nothing."""
    projects = tmp_path / "projects"
    entries = [dto("a"), dto("b")]
    write_store(projects, entries, project_cwd="/data/p", syntax=SYNTAX)
    idx1 = (projects / "-data-p" / "memory" / "MEMORY.md").read_text(encoding="utf-8")
    write_store(projects, entries, project_cwd="/data/p", syntax=SYNTAX)
    idx2 = (projects / "-data-p" / "memory" / "MEMORY.md").read_text(encoding="utf-8")
    assert idx1 == idx2
    assert idx2.count(f"csm:start id={MARKER_ID}") == 1


def test_removing_an_entry_prunes_its_body(tmp_path):
    projects = tmp_path / "projects"
    write_store(projects, [dto("a"), dto("b")], project_cwd="/data/p", syntax=SYNTAX)
    res = write_store(projects, [dto("a")], project_cwd="/data/p", syntax=SYNTAX)
    mem = projects / "-data-p" / "memory"
    assert (mem / "csm_a.md").is_file()
    assert not (mem / "csm_b.md").exists()
    assert "csm_b.md" in res["pruned"]
    assert "](csm_b.md)" not in (mem / "MEMORY.md").read_text(encoding="utf-8")


def test_empty_entries_removes_the_block_entirely(tmp_path):
    projects = tmp_path / "projects"
    mem = projects / "-data-p" / "memory"
    mem.mkdir(parents=True)
    (mem / "MEMORY.md").write_text("- [theirs](t.md) — keep\n", encoding="utf-8")
    write_store(projects, [dto("a")], project_cwd="/data/p", syntax=SYNTAX)
    write_store(projects, [], project_cwd="/data/p", syntax=SYNTAX)
    idx = (mem / "MEMORY.md").read_text(encoding="utf-8")
    assert MARKER_ID not in idx
    assert "- [theirs](t.md) — keep" in idx


def test_no_index_invented_for_never_opened_project(tmp_path):
    """An empty push into an unknown project must not fabricate a store."""
    projects = tmp_path / "projects"
    res = write_store(projects, [], project_cwd="/never/opened", syntax=SYNTAX)
    assert res["root"] is None
    assert not (projects / "-never-opened").exists()


def test_write_requires_project_cwd(tmp_path):
    with pytest.raises(ValueError):
        write_store(tmp_path, [dto("a")], project_cwd=None, syntax=SYNTAX)


# ---- read-back / echo protection ------------------------------------

def test_read_store_excludes_csm_files(tmp_path):
    """Echo protection is structural: our own pushes must not read back."""
    projects = tmp_path / "projects"
    write_store(projects, [dto("mine")], project_cwd="/data/p", syntax=SYNTAX)
    mem = projects / "-data-p" / "memory"
    (mem / "theirs.md").write_text(
        "---\nname: Their fact\ndescription: their hook\nmetadata:\n  type: feedback\n---\n\nbody here\n",
        encoding="utf-8",
    )

    got = read_store(projects, "/data/p")
    assert [g["title"] for g in got] == ["Their fact"]
    assert got[0]["kind"] == "feedback"
    assert got[0]["summary"] == "their hook"
    assert got[0]["origin_ref"] == "theirs.md"


def test_read_store_skips_index_and_unparseable(tmp_path):
    projects = tmp_path / "projects"
    mem = projects / "-data-p" / "memory"
    mem.mkdir(parents=True)
    (mem / "MEMORY.md").write_text("- [x](y.md) — z\n", encoding="utf-8")
    (mem / "no_frontmatter.md").write_text("just prose\n", encoding="utf-8")
    assert read_store(projects, "/data/p") == []


def test_read_store_tolerates_loose_frontmatter(tmp_path):
    """A strict YAML load would reject files that are perfectly usable."""
    projects = tmp_path / "projects"
    mem = projects / "-data-p" / "memory"
    mem.mkdir(parents=True)
    (mem / "loose.md").write_text(
        "---\nname: Has: a colon\ndescription: also: colons, and  spaces \n"
        "metadata:\n  type: nonsense\n---\n\nbody\n",
        encoding="utf-8",
    )
    got = read_store(projects, "/data/p")
    assert got[0]["title"] == "Has: a colon"
    # Unknown kind falls back rather than failing the whole ingest.
    assert got[0]["kind"] == "project"


def test_roundtrip_write_then_read_is_empty(tmp_path):
    """Full circle: everything CSM writes is invisible to ingest."""
    projects = tmp_path / "projects"
    write_store(
        projects, [dto("a"), dto("b"), dto("c")], project_cwd="/data/p", syntax=SYNTAX,
    )
    assert read_store(projects, "/data/p") == []

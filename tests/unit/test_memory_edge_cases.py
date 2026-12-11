"""Edge cases for the memory store that the happy-path tests don't reach.

Each of these is a failure mode with a real cost attached, not a
completeness exercise: a key that escapes its directory, a body that
survives a round trip wrong, an agent stuck in a sentinel forever.
"""
from __future__ import annotations

import os
import tempfile

import pytest
from csm.backends.base import MarkerSyntax
from csm.models import Base
from csm.modules.memory.claude_store import read_store, write_store
from csm.modules.memory.codex_store import write_store as codex_write
from csm.modules.memory.render import (
    body_filename,
    parse_claude_body,
    render_claude_body,
    render_claude_index,
    render_codex_summary_route,
)
from csm.modules.memory.store import MemoryStore, normalise_key
from csm.modules.memory.writer import MemoryWriter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.unit.test_memory_writer import FakeAdapter, FakeRegistry

SYNTAX = MarkerSyntax.html_comment()


@pytest.fixture
async def db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    yield sm
    await engine.dispose()
    os.unlink(path)


def dto(key, **over):
    from csm.modules.memory.store import MemoryEntryDTO

    base = dict(
        key=key, title="T", summary="hook", body="B", kind="project",
        project_cwd="/data/p",
    )
    return MemoryEntryDTO(**{**base, **over})


# ---- key safety -----------------------------------------------------

@pytest.mark.parametrize(
    "attack",
    ["../../etc/passwd", "..", "a/b", "a\\b", "a\x00b", "  ../x  "],
)
def test_key_cannot_escape_its_directory(attack):
    """The key becomes a filename; traversal must not survive normalisation."""
    try:
        key = normalise_key(attack)
    except ValueError:
        return  # rejected outright is also a correct answer
    assert "/" not in key and "\\" not in key and ".." not in key
    assert "\x00" not in key
    fn = body_filename(key)
    assert fn.startswith("csm_") and "/" not in fn


def test_body_filename_is_stable_for_the_same_key():
    assert body_filename("abc") == body_filename("abc") == "csm_abc.md"


# ---- content round-tripping -----------------------------------------

def test_body_with_frontmatter_delimiters_round_trips():
    """A body containing `---` must not truncate the parse."""
    body = "第一段\n\n---\n\n第二段里有分隔符\n"
    text = render_claude_body(dto("k", body=body, title="标题", summary="钩子"))
    parsed = parse_claude_body(text, fallback_key="k")
    assert parsed is not None
    assert "第二段里有分隔符" in parsed["body"]
    assert parsed["title"] == "标题"


def test_multiline_summary_collapses_in_the_index():
    """A newline in the index would break the one-line-per-entry format."""
    line = render_claude_index([dto("k", summary="第一行\n第二行\t带制表符")])
    assert line.count("\n") == 0
    assert "第一行 第二行 带制表符" in line


def test_summary_route_stays_small_with_pathological_input():
    """Long titles / many projects must not inflate the always-loaded file."""
    entries = [
        dto(f"k{i}", title="很长的标题" * 40, project_cwd=f"/repo/{i}")
        for i in range(200)
    ]
    route = render_codex_summary_route(entries)
    assert len(route.encode("utf-8")) < 512
    assert "很长的标题" not in route


def test_empty_index_renders_a_placeholder_not_an_empty_block():
    """An empty fence body breaks the replace regex, which needs a line."""
    out = render_claude_index([])
    assert out.strip() != ""


# ---- disk-level edges ------------------------------------------------

def test_large_body_survives_write_and_prune(tmp_path):
    big = "行\n" * 50_000
    write_store(tmp_path, [dto("big", body=big)], project_cwd="/data/p", syntax=SYNTAX)
    path = tmp_path / "-data-p" / "memory" / "csm_big.md"
    assert path.stat().st_size > 100_000
    write_store(tmp_path, [], project_cwd="/data/p", syntax=SYNTAX)
    assert not path.exists()


def test_unreadable_file_does_not_abort_ingest(tmp_path):
    """One bad file must not cost you the other twenty."""
    mem = tmp_path / "-data-p" / "memory"
    mem.mkdir(parents=True)
    (mem / "good.md").write_text(
        "---\nname: Good\ndescription: d\nmetadata:\n  type: project\n---\n\nbody\n",
        encoding="utf-8",
    )
    bad = mem / "bad.md"
    bad.write_bytes(b"\xff\xfe binary garbage \x00")
    got = read_store(tmp_path, "/data/p")
    assert [g["title"] for g in got] == ["Good"]


def test_index_without_trailing_newline_still_appends_cleanly(tmp_path):
    mem = tmp_path / "-data-p" / "memory"
    mem.mkdir(parents=True)
    (mem / "MEMORY.md").write_text("- [theirs](t.md) — no trailing newline", encoding="utf-8")
    write_store(tmp_path, [dto("a")], project_cwd="/data/p", syntax=SYNTAX)
    idx = (mem / "MEMORY.md").read_text(encoding="utf-8")
    assert "- [theirs](t.md) — no trailing newline" in idx
    assert "](csm_a.md)" in idx


def test_codex_registry_survives_repeated_empty_pushes(tmp_path):
    """Removing twice must not eat codex's own content on the second pass."""
    from csm.modules.memory.codex_store import REGISTRY_NAME, store_root

    root = store_root(tmp_path)
    root.mkdir(parents=True)
    (root / REGISTRY_NAME).write_text("# Memory\n\n- codex's own\n", encoding="utf-8")
    codex_write(tmp_path, [dto("a")], syntax=SYNTAX)
    codex_write(tmp_path, [], syntax=SYNTAX)
    codex_write(tmp_path, [], syntax=SYNTAX)
    assert "- codex's own" in (root / REGISTRY_NAME).read_text(encoding="utf-8")


# ---- recovery --------------------------------------------------------

async def test_agent_recovers_after_a_transient_failure(db):
    """UNKNOWN means retry-OK — the next tick must actually retry.

    A sentinel that silently became permanent would leave an agent one
    transient disk error away from never receiving another memory.
    """
    async with db() as s:
        store = MemoryStore(s)
        await store.create(
            title="t", summary="h", body="b", project_cwd="/r1",
            share_scope=["flaky"], key="t",
        )
        await s.commit()

    flaky = FakeAdapter("flaky", global_store=True, boom=OSError("transient"))
    writer = MemoryWriter(db, FakeRegistry([flaky]))
    assert (await writer.push_all(["flaky"]))[0]["status"] == "error"

    flaky._boom = None
    res = await writer.push_all(["flaky"])
    assert res[0]["status"] == "ok"
    assert flaky.calls and flaky.calls[-1][1] == ["t"]

    async with db() as s:
        row = await MemoryStore(s).get_by_key("t")
        assert row.last_synced_hashes["flaky"] not in ("UNKNOWN", "UNSUPPORTED")


async def test_unsupported_agent_is_not_retried_every_tick(db):
    """UNSUPPORTED is terminal — probing a capability-less adapter forever
    is exactly the churn the sentinel vocabulary exists to stop."""
    async with db() as s:
        store = MemoryStore(s)
        await store.create(
            title="t", summary="h", body="b", project_cwd="/r1",
            share_scope=["plain"], key="t",
        )
        await s.commit()

    plain = FakeAdapter("plain", global_store=True, caps=set())
    writer = MemoryWriter(db, FakeRegistry([plain]))
    await writer.push_all(["plain"])
    await writer.push_all(["plain"])
    assert plain.calls == []


async def test_entry_with_no_scope_reaches_nobody(db):
    async with db() as s:
        store = MemoryStore(s)
        await store.create(
            title="private", summary="h", body="b", project_cwd="/r1",
            share_scope=[], key="private",
        )
        await s.commit()

    ad = FakeAdapter("codex", global_store=True)
    res = await MemoryWriter(db, FakeRegistry([ad])).push_all(["codex"])
    assert ad.calls == []
    assert res[0]["detail"] == "no changes"

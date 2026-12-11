"""Unit tests for MemoryStore — key discipline, hashing, fanout diffing."""
from __future__ import annotations

import os
import tempfile

import pytest
from csm.models import Base, MemoryEntry
from csm.modules.memory.store import (
    MemoryStore,
    content_hash,
    normalise_key,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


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


# ---- key discipline -------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("main sync 完成后切回 llj_dev", "main-sync-llj-dev"),
        ("APK build / lint hangs", "apk-build-lint-hangs"),
        ("already-a-key", "already-a-key"),
        ("  Leading and trailing  ", "leading-and-trailing"),
        ("dots.and_underscores", "dots-and-underscores"),
        ("UPPER CASE", "upper-case"),
    ],
)
def test_normalise_key(raw, expected):
    assert normalise_key(raw) == expected


def test_normalise_key_is_marker_safe():
    """The key is also a marker id; the fence regex must match it back."""
    from csm.backends.base import MarkerSyntax
    from csm.modules.sync.marker_block import replace_or_append_marker_block

    syntax = MarkerSyntax.html_comment()
    key = normalise_key("A weird / title: with 標點")
    once = replace_or_append_marker_block("", syntax, key, "body-1")
    twice = replace_or_append_marker_block(once, syntax, key, "body-2")
    # Replaced in place, not appended a second time.
    assert twice.count(f"csm:start id={key}") == 1
    assert "body-1" not in twice
    assert "body-2" in twice


def test_normalise_key_rejects_empty():
    """An unusable key must raise, not silently become ''.

    `csm_.md` plus a marker id of '' would collide with every other
    empty-keyed entry, which is a data-loss bug, not a cosmetic one.
    """
    for raw in ("", "   ", "。。。", "###"):
        with pytest.raises(ValueError):
            normalise_key(raw)


def test_normalise_key_length_cap():
    key = normalise_key("x" * 200)
    assert len(key) <= 64
    from csm.modules.memory.store import KEY_RE
    assert KEY_RE.match(key)


async def test_allocate_key_suffixes_on_collision(db):
    """Two different facts that slug the same stay two facts."""
    async with db() as s:
        store = MemoryStore(s)
        a = await store.create(title="Deploy notes", summary="s", body="b")
        b = await store.create(title="deploy  notes!", summary="s2", body="b2")
        assert a.key == "deploy-notes"
        assert b.key == "deploy-notes-2"
        assert a.body != b.body


# ---- content hashing ------------------------------------------------

async def test_hash_ignores_non_materialised_fields(db):
    """Scope / sync bookkeeping edits must not look like content changes.

    Otherwise adding one agent to one entry re-pushes the whole corpus.
    """
    async with db() as s:
        store = MemoryStore(s)
        row = await store.create(title="t", summary="s", body="b", share_scope=["claude"])
        before = content_hash(row)

        row.share_scope = ["claude", "codex"]
        MemoryStore.mark_synced(row, "claude")
        row.origin_ref = "session-123"
        await s.flush()
        assert content_hash(row) == before

        await store.update(row, body="b-changed")
        assert content_hash(row) != before


async def test_archiving_changes_the_hash(db):
    """Archive must register as a change or the removal never fans out."""
    async with db() as s:
        store = MemoryStore(s)
        row = await store.create(title="t", summary="s", body="b")
        before = content_hash(row)
        await store.archive(row)
        assert content_hash(row) != before


async def test_needs_push_on_sentinels(db):
    """A sentinel is never a content hash, so it always reads as pending."""
    from csm.modules.sync.sentinels import (
        HASH_SENTINEL_UNKNOWN,
        HASH_SENTINEL_UNSUPPORTED,
    )

    async with db() as s:
        store = MemoryStore(s)
        row = await store.create(title="t", summary="s", body="b", share_scope=["codex"])
        assert MemoryStore.needs_push(row, "codex")

        MemoryStore.mark_synced(row, "codex")
        assert not MemoryStore.needs_push(row, "codex")

        for sentinel in (HASH_SENTINEL_UNSUPPORTED, HASH_SENTINEL_UNKNOWN):
            MemoryStore.mark_synced(row, "codex", sentinel)
            assert MemoryStore.needs_push(row, "codex")


# ---- fanout diffing -------------------------------------------------

async def test_fanout_split_live_and_archived(db):
    async with db() as s:
        store = MemoryStore(s)
        live = await store.create(title="live", summary="s", body="b", share_scope=["codex"])
        gone = await store.create(title="gone", summary="s", body="b", share_scope=["codex"])
        MemoryStore.mark_synced(gone, "codex")
        await store.archive(gone)
        other = await store.create(title="other", summary="s", body="b", share_scope=["claude"])

        got_live, got_remove = await store.entries_for_fanout("codex")
        assert [r.key for r in got_live] == [live.key]
        assert [r.key for r in got_remove] == [gone.key]
        assert other.key not in {r.key for r in got_live + got_remove}


async def test_dropping_an_agent_from_scope_schedules_removal(db):
    """Revoking scope must strip the copy, not just stop updating it.

    Only leaving it out of `live` would leave the agent holding a fact the
    user believes they revoked — the orphan-block failure mode.
    """
    async with db() as s:
        store = MemoryStore(s)
        row = await store.create(
            title="secret", summary="s", body="b", share_scope=["claude", "codex"],
        )
        MemoryStore.mark_synced(row, "codex")

        await store.update(row, share_scope=["claude"])
        live, remove = await store.entries_for_fanout("codex")
        assert [r.key for r in remove] == [row.key]
        assert live == []

        # And once stripped, it stops showing up at all.
        MemoryStore.forget_agent(row, "codex")
        live2, remove2 = await store.entries_for_fanout("codex")
        assert live2 == [] and remove2 == []


async def test_list_hides_archived_by_default(db):
    async with db() as s:
        store = MemoryStore(s)
        keep = await store.create(title="keep", summary="s", body="b")
        drop = await store.create(title="drop", summary="s", body="b")
        await store.archive(drop)

        assert [r.key for r in await store.list()] == [keep.key]
        both = await store.list(include_archived=True)
        assert {r.key for r in both} == {keep.key, drop.key}


async def test_list_filters(db):
    async with db() as s:
        store = MemoryStore(s)
        await store.create(
            title="a", summary="s", body="b", project_cwd="/p1", kind="feedback",
        )
        await store.create(
            title="b", summary="s", body="b", project_cwd="/p2", kind="project",
        )
        assert len(await store.list(project_cwd="/p1")) == 1
        assert len(await store.list(kind="project")) == 1
        assert len(await store.list(origin="manual")) == 2


async def test_create_rejects_bad_kind(db):
    async with db() as s:
        store = MemoryStore(s)
        with pytest.raises(ValueError):
            await store.create(title="t", summary="s", body="b", kind="nonsense")


async def test_key_is_unique_at_db_level(db):
    """Belt and braces: allocate_key is the gate, the constraint is the floor."""
    from sqlalchemy.exc import IntegrityError

    async with db() as s:
        s.add(MemoryEntry(key="dup", title="a", summary="s", body="b"))
        s.add(MemoryEntry(key="dup", title="b", summary="s", body="b"))
        with pytest.raises(IntegrityError):
            await s.flush()

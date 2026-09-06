"""RingBuffer — retention, frame-aware eviction, and the cost of both.

The behaviour that matters is not "holds bytes" but "holds the bytes worth
replaying". A codex session whose TUI repaints a band of rows on every spinner
tick will otherwise fill the ring with animation and evict the conversation;
the terminal then replays as a blank screen with a status line.
"""
from __future__ import annotations

from csm.modules.session_manager.ring_buffer import RingBuffer

SPINNER = (
    b"\x1b[?2026h"
    b"\x1b[28;2H\x1b[0m\x1b[49m\x1b[K"
    b"\x1b[34;78H\x1b[0m\x1b[49m\x1b[K"
    b"\x1b[?25h\x1b[32;3H\x1b[?2026l"
    b"\x1b]0;\xe2\xa0\x8b repo\x07"
)


def _text_frame(n: int) -> bytes:
    return b"\x1b[?2026h\x1b[28;2H\x1b[K" + f"line {n}".encode() + b"\x1b[?2026l"


# ---------------------------------------------------------------------------
# basic contract, unchanged
# ---------------------------------------------------------------------------


def test_keeps_everything_under_capacity():
    r = RingBuffer(capacity=1000)
    r.write(b"abc")
    r.write(b"def")
    assert r.snapshot() == b"abcdef"


def test_snapshot_never_exceeds_capacity():
    r = RingBuffer(capacity=256)
    for _ in range(500):
        r.write(b"x" * 64)
    assert len(r.snapshot()) <= 256


def test_an_oversized_single_write_keeps_only_its_tail():
    r = RingBuffer(capacity=100)
    r.write(b"y" * 500)
    snap = r.snapshot()
    assert len(snap) == 100
    assert snap == b"y" * 100


def test_clear_empties_the_ring():
    r = RingBuffer(capacity=100)
    r.write(b"abc")
    r.clear()
    assert r.snapshot() == b""
    assert r.size() == 0


def test_empty_write_is_a_no_op():
    r = RingBuffer(capacity=100)
    r.write(b"")
    assert r.snapshot() == b""


# ---------------------------------------------------------------------------
# compaction — the actual fix
# ---------------------------------------------------------------------------


def test_repaint_flood_does_not_evict_real_text():
    """The regression this exists for.

    Interleave text with animation at the ratio the real trace showed (~80
    spinner frames per turn) and feed several times the capacity. Under plain
    byte eviction almost every turn is gone; compaction keeps them because the
    spinner frames are redundant, not because the ring got bigger.

    Measured on a 300-turn synthetic session at 256 KiB capacity: plain
    eviction retained 40/300, compaction retained 300/300.
    """
    r = RingBuffer(capacity=8192)
    fed = 0
    for i in range(60):
        chunk = _text_frame(i)
        r.write(chunk)
        fed += len(chunk)
        for _ in range(80):
            r.write(SPINNER)
            fed += len(SPINNER)
    assert fed > 8192 * 4, "test must overflow the ring several times over"

    snap = r.snapshot()
    kept = [i for i in range(60) if f"line {i}".encode() in snap]
    assert len(kept) >= 50, f"only kept {len(kept)}: {kept}"
    assert 59 in kept, "the newest text must always survive"


def test_compaction_shrinks_the_snapshot_below_capacity():
    """Reclaimed space shows up as a smaller payload, not just older history.

    A replay that is 4x smaller is also 4x less for the client to parse on
    attach, which is the same win from the other end.
    """
    r = RingBuffer(capacity=64 * 1024)
    for i in range(200):
        r.write(_text_frame(i))
        for _ in range(80):
            r.write(SPINNER)
    # 200 turns of text plus one retained repaint per consolidation.
    assert len(r.snapshot()) < 24 * 1024


def test_append_only_output_is_still_evicted_oldest_first():
    """Compaction must not resurrect or reorder anything for a producer that
    emits no frames at all — claude's shape."""
    r = RingBuffer(capacity=1024)
    for i in range(300):
        r.write(f"line {i}\r\n".encode())
    snap = r.snapshot()
    assert b"line 299" in snap
    assert b"line 0\r\n" not in snap


def test_append_only_output_skips_the_scan_entirely():
    """An append-only producer pays one substring search, not a scan.

    Exactness matters here. An earlier version used a reclaim-ratio heuristic
    with an N-pass back-off, and because un-compacted bytes were folded into
    the already-scanned prefix they could never be reclaimed later — a single
    unlucky window permanently cost ~4x the retention. A frame marker either is
    or is not present, so there is no window to get unlucky in.
    """
    from unittest.mock import patch

    r = RingBuffer(capacity=512)
    with patch(
        "csm.modules.session_manager.ring_buffer.compact_frames",
        side_effect=AssertionError("must not scan frameless output"),
    ):
        for _ in range(200):
            r.write(b"z" * 64)
    assert len(r.snapshot()) <= 512


def test_size_tracks_the_consolidated_buffer():
    r = RingBuffer(capacity=1024)
    for _ in range(400):
        r.write(SPINNER)
    assert r.size() == len(r.snapshot()) or r.size() <= r._hard_cap
    assert r.size() <= r._hard_cap


# ---------------------------------------------------------------------------
# cut position
# ---------------------------------------------------------------------------


def test_eviction_does_not_leave_a_truncated_escape_sequence():
    """Chunk-boundary eviction used to cut mid-sequence; xterm then parses the
    tail as garbage and often swallows the real bytes after it."""
    r = RingBuffer(capacity=300)
    for i in range(200):
        r.write(b"\x1b[38;5;%dm" % (i % 250) + b"text\x1b[0m")
    snap = r.snapshot()
    assert snap.startswith(b"\x1b") or snap == b""


def test_replay_starts_at_an_escape_never_mid_sequence():
    r = RingBuffer(capacity=2048)
    for _ in range(400):
        r.write(SPINNER)
    snap = r.snapshot()
    assert snap.startswith(b"\x1b")


def test_eviction_never_empties_a_buffer_it_should_have_trimmed():
    """Regression: cutting used to skip ahead to the next frame boundary.

    With a capacity smaller than that search horizon the cut could run past
    every remaining byte. Measured on a real codex stream at 64 KiB: 14297
    retained characters -> 0, i.e. the fix for a blank terminal produced a
    blank terminal.
    """
    r = RingBuffer(capacity=4096)
    # Escape-rich but frame-free: exactly the shape that used to over-drop.
    for i in range(2000):
        r.write(b"\x1b[%dmpayload-%d " % (30 + i % 8, i))
    snap = r.snapshot()
    assert len(snap) > 2048, f"kept only {len(snap)} bytes of a 4096 ring"
    assert b"payload-1999" in snap


def test_utf8_is_never_split_by_eviction():
    r = RingBuffer(capacity=200)
    for _ in range(200):
        r.write("汉字测试".encode())
    r.snapshot().decode("utf-8")  # must not raise

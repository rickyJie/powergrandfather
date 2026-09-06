"""Frame-aware compaction and cutting for the PTY replay buffer.

Motivated by a real codex session that replayed as a blank terminal. Its 1 MiB
ring held 4875 synchronized-update frames of which 70.6% carried no printable
character — codex repainting its composer band on every spinner tick had
evicted the entire conversation, and the replay was nothing but instructions
to blank rows 28-34.

The rules under test are the two halves of the fix: drop repaint frames that a
later frame supersedes, and never begin a replay inside a truncated escape
sequence.
"""
from __future__ import annotations

from csm.modules.session_manager.terminal_replay import (
    SYNC_BEGIN,
    SYNC_END,
    compact_frames,
    frame_is_droppable,
    iter_frames,
    safe_cut_index,
)

# A verbatim codex repaint frame: position + erase-to-EOL across a band of
# rows, cursor restore, then the animated spinner pushed into the window title.
SPINNER = (
    b"\x1b[?2026h"
    b"\x1b[28;2H\x1b[0m\x1b[49m\x1b[K"
    b"\x1b[29;38H\x1b[0m\x1b[49m\x1b[K"
    b"\x1b[34;78H\x1b[0m\x1b[49m\x1b[K"
    b"\x1b[39m\x1b[49m\x1b[0m\x1b[0 q\x1b[?25h\x1b[32;3H"
    b"\x1b[?2026l"
    b"\x1b]0;\xe2\xa0\x8b PowerGrandFather-public\x07"
)
WITH_TEXT = (
    b"\x1b[?2026h\x1b[28;2H\x1b[K" + "• 明白".encode() + b"\x1b[?2026l"
)


# ---------------------------------------------------------------------------
# frame_is_droppable
# ---------------------------------------------------------------------------


def test_a_pure_repaint_frame_is_droppable():
    assert frame_is_droppable(SPINNER)


def test_a_frame_with_text_is_not_droppable():
    assert not frame_is_droppable(WITH_TEXT)


def test_a_spinner_in_the_window_title_does_not_count_as_content():
    """OSC title is not screen content — the last one wins.

    Without this, every codex frame looks like it carries content (the braille
    spinner glyph lives in the title) and nothing would ever be reclaimed.
    """
    assert b"\xe2\xa0\x8b" in SPINNER  # the spinner glyph really is in there
    assert frame_is_droppable(SPINNER)


def test_frames_that_scroll_or_clear_are_never_droppable():
    """Textless is not enough — dropping these would move later output.

    The whitelist is deliberately narrow: keeping a frame costs a few hundred
    bytes, wrongly dropping one corrupts the screen.
    """
    for seq in (
        b"\x1b[2J",        # erase display
        b"\x1b[S",         # scroll up
        b"\x1b[T",         # scroll down
        b"\x1b[3L",        # insert lines
        b"\x1b[2M",        # delete lines
        b"\x1b[1;40r",     # set scroll region
        b"\x1b[?1049h",    # alt screen
        b"\x1b[s",         # save cursor
        b"\x1b7",          # save cursor (7-bit)
    ):
        frame = SYNC_BEGIN + b"\x1b[28;2H\x1b[K" + seq + SYNC_END
        assert not frame_is_droppable(frame), f"{seq!r} must block dropping"


def test_position_and_erase_only_sequences_stay_droppable():
    frame = (
        SYNC_BEGIN + b"\x1b[10;1H\x1b[K\x1b[5X\x1b[2A\x1b[3C"
        b"\x1b[0m\x1b[?25l\x1b[0 q" + SYNC_END
    )
    assert frame_is_droppable(frame)


# ---------------------------------------------------------------------------
# compact_frames
# ---------------------------------------------------------------------------


def test_compaction_drops_repaints_and_keeps_text():
    data = SPINNER * 50 + WITH_TEXT + SPINNER * 50
    out = compact_frames(data)
    assert WITH_TEXT in out
    assert out.count(SYNC_BEGIN) == 2  # the text frame + the final repaint
    assert len(out) < len(data) // 10


def test_the_last_frame_survives_even_when_droppable():
    """It is the frame that establishes the state the dropped ones led to."""
    data = SPINNER * 20
    out = compact_frames(data)
    assert out.endswith(SPINNER)
    assert out.count(SYNC_BEGIN) == 1


def test_bytes_before_the_first_frame_are_preserved():
    """Scrollback printed before the TUI started drawing is real history."""
    data = b"$ codex\r\nhello world\r\n" + SPINNER * 5
    out = compact_frames(data)
    assert out.startswith(b"$ codex\r\nhello world\r\n")


def test_output_with_no_frames_is_returned_untouched():
    """claude emits no synchronized frames at all — it must not be rewritten."""
    data = b"plain append-only output\r\n" * 100
    assert compact_frames(data) is data or compact_frames(data) == data


def test_compaction_is_idempotent():
    data = SPINNER * 30 + WITH_TEXT + SPINNER * 30
    once = compact_frames(data)
    assert compact_frames(once) == once


def test_inter_frame_bytes_travel_with_their_frame():
    """A dropped frame takes its trailing title update with it.

    Otherwise the reclaim would be a fraction of what it should be — the title
    writes alone were 5.3% of the measured buffer.
    """
    out = compact_frames(SPINNER * 10)
    assert out.count(b"\x1b]0;") == 1


# ---------------------------------------------------------------------------
# safe_cut_index
# ---------------------------------------------------------------------------


def test_cut_lands_on_the_nearest_escape():
    data = b"aaaaaaaa\x1b[31mred"
    at = safe_cut_index(data, 2)
    assert at == data.index(b"\x1b")


def test_cut_never_skips_ahead_to_align_on_a_frame():
    """It must take the NEAREST escape, not the next frame start.

    An earlier version preferred a synchronized-frame boundary so the client
    would see whole frames from byte zero, searching up to MAX_BOUNDARY_SCAN
    ahead. On a real codex stream at 64 KiB capacity that discarded everything
    between the cut and the far-away frame — retained characters went 14297 ->
    0, an empty terminal, which is the very bug this module exists to fix. The
    alignment bought nothing: an unmatched `ESC[?2026l` is a no-op.
    """
    filler = b"\x1b[31m" + b"content " * 500     # escapes, but no frame start
    data = b"xxxxx" + filler + SYNC_BEGIN
    at = safe_cut_index(data, 3)
    assert at == 5, "must stop at the first ESC, not run on to the frame"
    assert len(data) - at > len(filler), "nearly all content must survive"


def test_cut_never_starts_inside_a_truncated_sequence():
    """The bug this replaces: chunk-boundary eviction split escape sequences.

    xterm.js then parses the tail as garbage, often swallowing real bytes after
    it.
    """
    data = b"\x1b[38;5;214mcolored text\x1b[0m" * 20
    for drop in range(1, 200):
        at = safe_cut_index(data, drop)
        assert at >= drop
        tail = data[at:]
        assert not tail or tail[0] == 0x1B or (tail[0] & 0xC0) != 0x80


def test_cut_does_not_split_a_utf8_character():
    data = "汉字汉字汉字".encode()  # 3 bytes each, no ESC anywhere
    for drop in range(1, len(data)):
        at = safe_cut_index(data, drop)
        assert (data[at] & 0xC0) != 0x80 if at < len(data) else True
        data[at:].decode("utf-8")  # must not raise


def test_cut_bounds_its_search_on_long_plain_text():
    """A long ESC-free run must not cause the whole buffer to be discarded."""
    from csm.modules.session_manager.terminal_replay import MAX_BOUNDARY_SCAN

    data = b"a" * (MAX_BOUNDARY_SCAN * 2) + b"\x1b[0m"
    at = safe_cut_index(data, 10)
    assert at - 10 <= MAX_BOUNDARY_SCAN


def test_degenerate_cuts():
    assert safe_cut_index(b"abc", 0) == 0
    assert safe_cut_index(b"abc", 99) == 3
    assert safe_cut_index(b"", 5) == 0


def test_iter_frames_covers_the_whole_tail():
    data = SPINNER * 3
    frames = iter_frames(data)
    assert len(frames) == 3
    assert frames[-1][1] == len(data)
    assert all(data[s:e].startswith(SYNC_BEGIN) for s, e in frames)
    assert SYNC_END in data[frames[0][0]:frames[0][1]]

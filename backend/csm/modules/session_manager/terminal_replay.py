"""Replay-buffer hygiene for PTY output: frame-aware compaction and cutting.

Two problems, both specific to full-screen TUI agents, both of which turn the
terminal view of a long-running session into a blank screen.

**1. Contentless repaint floods the ring.**

Codex draws its composer + status area by repainting a fixed band of rows
inside a synchronized-update frame (`ESC[?2026h` … `ESC[?2026l`) on every
spinner tick. A measured real session: 4875 frames retained in 1 MiB, of which
**70.6% carried no printable character at all** — pure "move to row 28, erase
to end of line, … move to row 34, erase to end of line". At ~205 bytes a frame
and a few frames a second that overwrites the whole 1 MiB ring in about 25
minutes, evicting every line of the actual conversation. The replay then
contains only instructions to blank rows 28-34, which xterm.js executes
faithfully: an empty screen with a status line. Claude does not do this at all
(zero `?2026` frames — its output is essentially append-only), which is why
this only ever bit codex sessions.

`compact_frames` drops those frames. It is safe precisely because they are
idempotent repaints of the same band: whatever they blank, the frame that
follows blanks and redraws again, so the terminal's final state is unchanged.
The last frame is always kept, and any frame containing a sequence that is not
provably position-local (scroll, screen clear, alt-screen, scroll-region…) is
kept too — the whitelist is deliberately narrow, since the cost of keeping a
frame is a few hundred bytes and the cost of wrongly dropping one is a corrupt
screen.

**2. The ring cuts wherever the arithmetic lands.**

Eviction dropped whole write-chunks, and a chunk boundary is wherever the PTY
read happened to split — routinely mid-escape-sequence. The client then gets a
replay starting with the tail of a truncated sequence, which xterm.js parses as
garbage or swallows along with the real bytes after it.

`safe_cut_index` moves the cut forward to a boundary that can be parsed from
cold: a synchronized-frame start if one is near, else the next ESC, else at
least a UTF-8 character boundary.

Kept out of `RingBuffer` so both rules can be tested as byte-string arithmetic
rather than through a live PTY.
"""
from __future__ import annotations

import re

SYNC_BEGIN = b"\x1b[?2026h"
SYNC_END = b"\x1b[?2026l"

# How far forward `safe_cut_index` will look for a clean boundary before giving
# up and settling for a UTF-8 boundary. Bounded so a long run of plain text
# (which has no ESC in it at all) cannot make us discard the whole buffer.
MAX_BOUNDARY_SCAN = 64 * 1024

# Escape sequences whose effect is confined to the cells the frame itself
# repaints, so that replaying a later frame fully supersedes an earlier one.
# CUP/HVP (H, f), cursor moves (A B C D E F G d), erase-in-line (K),
# erase-chars (X), SGR (m), DECSCUSR (` q`), and the two private modes we
# actually see: cursor visibility (?25) and synchronized update (?2026).
#
# Everything else — erase-in-display (J), scroll (S, T, L, M), scroll region
# (r), alt screen (?1049), save/restore cursor (s, u, 7, 8) — makes a frame
# non-droppable, because dropping it would change where later output lands.
_SAFE_CSI = re.compile(
    rb"\x1b\["
    rb"(?:\?(?:25|2026)[hl]"          # cursor visibility / synchronized update
    rb"|[0-9;]*\x20q"                  # DECSCUSR (space intermediate)
    rb"|[0-9;]*[HfABCDEFGdKXm])"       # position / erase-line / erase-char / SGR
)
# OSC (window title etc). Not screen content: the last one wins, so a dropped
# one is invisible. This is what keeps the animated spinner in codex's TITLE
# from making every frame look like it carries content.
_OSC = re.compile(rb"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANY_CSI = re.compile(rb"\x1b\[[0-9;?]*[\x20-\x2f]*[\x40-\x7e]")
_OTHER_ESC = re.compile(rb"\x1b[()#][0-9A-Za-z]|\x1b[=>78MDEHc]")


def iter_frames(data: bytes) -> list[tuple[int, int]]:
    """(start, end) of each synchronized frame unit in `data`.

    A unit runs from one `ESC[?2026h` up to the next one, so trailing
    inter-frame bytes (the window-title update codex emits after `?2026l`)
    belong to the frame that produced them and are dropped with it.
    """
    starts = [m.start() for m in re.finditer(re.escape(SYNC_BEGIN), data)]
    if not starts:
        return []
    bounds = starts + [len(data)]
    return [(bounds[i], bounds[i + 1]) for i in range(len(starts))]


def frame_is_droppable(frame: bytes) -> bool:
    """True when replaying a later frame makes this one redundant.

    Requires BOTH: no printable output of its own, and nothing outside the
    position-local whitelist. Either one alone is not enough — a frame can be
    textless and still scroll the screen.
    """
    rest = _OSC.sub(b"", frame)
    rest = _SAFE_CSI.sub(b"", rest)
    # Any escape sequence the whitelist did not consume disqualifies the frame.
    if _ANY_CSI.search(rest) or _OTHER_ESC.search(rest) or b"\x1b" in rest:
        return False
    # Anything printable left is real output and must survive.
    return not rest.strip(b"\r\n\x07\x00\x0b\x0c\x08 ")


def compact_frames(data: bytes) -> bytes:
    """Drop redundant repaint frames, preserving the terminal's final state.

    The final frame is always kept even if droppable: it is the one that
    establishes the state everything before it was superseded by.
    """
    frames = iter_frames(data)
    if len(frames) < 2:
        return data
    out = bytearray(data[: frames[0][0]])  # bytes before the first frame
    last_index = len(frames) - 1
    for i, (start, end) in enumerate(frames):
        if i != last_index and frame_is_droppable(data[start:end]):
            continue
        out += data[start:end]
    return bytes(out)


def _utf8_boundary(data: bytes, index: int) -> int:
    """Advance `index` off a UTF-8 continuation byte (0b10xxxxxx)."""
    limit = min(len(data), index + 4)
    while index < limit and (data[index] & 0xC0) == 0x80:
        index += 1
    return index


def safe_cut_index(data: bytes, min_drop: int) -> int:
    """Smallest index >= `min_drop` that a terminal can start parsing at cold.

    The NEAREST escape byte, then a UTF-8 boundary as a fallback. Nothing else:
    the only property required is that a replay never begins inside a truncated
    sequence, and an ESC is by definition the start of one.

    An earlier version preferred the next *synchronized-frame* start so the
    client would see whole frames from byte zero. Measured on a real codex
    stream, that was badly wrong: the search ran up to `MAX_BOUNDARY_SCAN`
    ahead, so when the next frame start was far away the cut discarded that
    much extra content — at a 64 KiB capacity it emptied the buffer completely
    (14297 retained characters -> 0). The alignment it bought is worth nothing
    anyway: an unmatched `ESC[?2026l` from a half-frame is a no-op, and the
    next full frame repaints the band regardless.
    """
    if min_drop <= 0:
        return 0
    if min_drop >= len(data):
        return len(data)
    at = data.find(b"\x1b", min_drop, min_drop + MAX_BOUNDARY_SCAN)
    if at != -1:
        return at
    return _utf8_boundary(data, min_drop)


__all__ = [
    "MAX_BOUNDARY_SCAN",
    "SYNC_BEGIN",
    "SYNC_END",
    "compact_frames",
    "frame_is_droppable",
    "iter_frames",
    "safe_cut_index",
]

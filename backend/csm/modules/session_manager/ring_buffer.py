"""Fixed-capacity byte ring buffer for replaying recent PTY output."""
from __future__ import annotations

import re
from threading import Lock

from csm.modules.session_manager.terminal_replay import (
    SYNC_BEGIN,
    compact_frames,
    safe_cut_index,
)

# Stateful DEC private modes that a cold xterm replay needs in order to keep
# input semantics compatible with the live TUI.  In particular, Codex enables
# the alternate screen + mouse reporting once at startup.  Once a byte-tail
# ring evicts that prologue, xterm otherwise opens a normal buffer with zero
# scrollback: wheel events are neither scrolled locally nor sent to Codex.
#
# Keep this deliberately narrower than "every private mode".  Replaying a
# display-only mode can have surprising side effects, while these modes affect
# buffer selection or user input routing.  47/1047/1049 cover alternate-screen
# variants used by different TUIs; 9/1000/1002/1003 and the encoding modes
# cover xterm mouse protocols; 1/1004/2004 preserve cursor-key, focus and paste
# input behaviour.
_REPLAY_PRIVATE_MODES = frozenset({
    1,
    9,
    47,
    1000,
    1002,
    1003,
    1004,
    1005,
    1006,
    1015,
    1016,
    1047,
    1049,
    2004,
})
_REPLAY_STATE_TOKEN = re.compile(
    rb"\x1bc|\x1b\[!p|\x1b\[\?([0-9;]*)([hl])"
)
_MODE_SCAN_TAIL_BYTES = 128


class RingBuffer:
    """Append-only ring of bytes with a hard cap on stored size.

    `snapshot()` returns a single bytes payload of the most recent ≤ capacity
    bytes. Eviction is frame-aware rather than chunk-aware, for two reasons
    found in a real codex session whose terminal replayed as a blank screen:

    - **Compaction.** A full-screen TUI that repaints a band of rows on every
      spinner tick fills this ring with frames that carry no text. Measured:
      70.6% of the 4875 frames retained in 1 MiB were pure "move, erase to end
      of line" — an animation had evicted the whole conversation. Those frames
      are idempotent repaints, so dropping all but the last leaves the terminal
      in the same state while freeing ~69% of the buffer for real history.

    - **Cut position.** Dropping whole write-chunks cut wherever the PTY read
      happened to split, routinely mid-escape-sequence, so a replay could begin
      with the tail of a truncated sequence. Cuts now land on a boundary a
      terminal can parse from cold.

    Compaction is INCREMENTAL: only bytes appended since the last pass are
    scanned, so every byte is examined exactly once over the session's life.
    Compacting the whole buffer on each overflow was O(n) per pass and measured
    ~800x slower on the PTY read path, which is not a trade worth making for a
    replay nicety. The already-compacted prefix is never rescanned — compaction
    is idempotent, so a second pass could not find anything anyway.

    A producer that emits no such frames at all (claude's output is essentially
    append-only) is filtered out by a single substring search before any
    scanning happens. That test is exact rather than a heuristic, which matters:
    an earlier version skipped compaction for N passes after one unproductive
    window, and because un-compacted bytes were folded into the scanned prefix
    they could never be reclaimed afterwards — one unlucky window permanently
    cost ~4x the retention.
    """

    # Grow this far past capacity before consolidating. The slack is what makes
    # the pass amortised rather than per-write.
    _SLACK = 1.25

    def __init__(self, capacity: int = 1024 * 1024):
        self.capacity = int(capacity)
        self._hard_cap = max(self.capacity + 1, int(self.capacity * self._SLACK))
        # Bytes already scanned by compaction, kept as one blob.
        self._compacted = b""
        # Chunks appended since; only these are scanned on the next pass.
        self._fresh: list[bytes] = []
        self._fresh_size = 0
        # Last explicit setting for each replay-relevant mode.  The sequence
        # counter preserves the order of the final settings, since mouse
        # protocol/encoding changes are order-sensitive in terminal parsers.
        self._replay_modes: dict[int, tuple[bool, int]] = {}
        self._mode_sequence = 0
        # PTY reads may split an escape sequence at any byte.  A short overlap
        # makes the incremental regex see a sequence once it is completed;
        # harmless re-matches only refresh the same final state and order.
        self._mode_scan_tail = b""
        self._truncated = False
        self._lock = Lock()

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            self._track_replay_modes_locked(data)
            # A single payload larger than the ring can only contribute its
            # tail. Track modes before slicing so a prologue in the evicted
            # part can be synthesized for a cold replay.
            if len(data) >= self.capacity:
                had_prior = bool(self._compacted or self._fresh_size)
                self._truncated = (
                    self._truncated or had_prior or len(data) > self.capacity
                )
                data = data[-self.capacity:]
                self._compacted = data
                self._fresh = []
                self._fresh_size = 0
                return
            self._fresh.append(data)
            self._fresh_size += len(data)
            if len(self._compacted) + self._fresh_size > self._hard_cap:
                self._consolidate_locked()

    def _track_replay_modes_locked(self, data: bytes) -> None:
        """Update terminal input/buffer mode state from one PTY write.

        The overlap handles escape sequences split between adjacent writes.
        RIS (``ESC c``) and DECSTR (``CSI ! p``) reset the tracked baseline so
        a later truncation cannot resurrect modes the application cleared.
        Caller holds ``self._lock``.
        """
        scan = self._mode_scan_tail + data
        for match in _REPLAY_STATE_TOKEN.finditer(scan):
            if match.group(1) is None:
                self._replay_modes.clear()
                continue
            enabled = match.group(2) == b"h"
            for raw_mode in match.group(1).split(b";"):
                if not raw_mode:
                    continue
                try:
                    mode = int(raw_mode)
                except ValueError:
                    continue
                if mode not in _REPLAY_PRIVATE_MODES:
                    continue
                self._mode_sequence += 1
                self._replay_modes[mode] = (enabled, self._mode_sequence)
        self._mode_scan_tail = scan[-_MODE_SCAN_TAIL_BYTES:]

    def _replay_mode_sequences_locked(self) -> list[bytes]:
        ordered = sorted(
            self._replay_modes.items(),
            key=lambda item: item[1][1],
        )
        return [
            f"\x1b[?{mode}{'h' if enabled else 'l'}".encode("ascii")
            for mode, (enabled, _sequence) in ordered
        ]

    def _prepend_replay_modes_locked(self, blob: bytes) -> bytes:
        """Fit the mode prologue and newest byte tail within ``capacity``."""
        sequences = self._replay_mode_sequences_locked()
        if not sequences:
            return blob

        # Tiny synthetic capacities can be smaller than the complete mode
        # state. Keep the most recently set complete sequences; never cut an
        # escape sequence merely to satisfy the byte contract.
        kept_reversed: list[bytes] = []
        prefix_size = 0
        for sequence in reversed(sequences):
            if prefix_size + len(sequence) > self.capacity:
                continue
            kept_reversed.append(sequence)
            prefix_size += len(sequence)
        prefix = b"".join(reversed(kept_reversed))
        tail_budget = self.capacity - len(prefix)
        if len(blob) > tail_budget:
            blob = blob[safe_cut_index(blob, len(blob) - tail_budget):]
        return prefix + blob

    def _consolidate_locked(self) -> None:
        """Fold `_fresh` into `_compacted` and trim. Caller holds the lock."""
        fresh = b"".join(self._fresh)
        self._fresh = []
        self._fresh_size = 0

        # One substring search decides whether the scan is worth starting.
        # An append-only producer never contains a frame marker, so it pays a
        # memchr per consolidation and nothing more.
        if SYNC_BEGIN in fresh:
            fresh = compact_frames(fresh)

        blob = self._compacted + fresh
        if len(blob) > self.capacity:
            blob = blob[safe_cut_index(blob, len(blob) - self.capacity):]
            self._truncated = True
        self._compacted = blob

    def snapshot(self) -> bytes:
        with self._lock:
            fresh = b"".join(self._fresh)
            # The tail has not been through a consolidation yet, so it is still
            # raw. Compact a copy: this is a read path (attach, persist,
            # shutdown), not the PTY loop, and leaving it raw would hand a
            # client up to a slack-margin's worth of pure repaint — which on
            # the session that prompted this was ~600 frames, most of the
            # payload. State is untouched; the next write still consolidates.
            if SYNC_BEGIN in fresh:
                fresh = compact_frames(fresh)
            blob = self._compacted + fresh
            # `write` allows transient overshoot up to the slack margin; the
            # published contract is "at most capacity bytes", and the persisted
            # .ansi file depends on it.
            truncated = self._truncated
            if len(blob) > self.capacity:
                blob = blob[safe_cut_index(blob, len(blob) - self.capacity):]
                truncated = True
            if truncated:
                blob = self._prepend_replay_modes_locked(blob)
            return blob

    def size(self) -> int:
        return len(self._compacted) + self._fresh_size

    def clear(self) -> None:
        with self._lock:
            self._compacted = b""
            self._fresh = []
            self._fresh_size = 0
            self._replay_modes.clear()
            self._mode_sequence = 0
            self._mode_scan_tail = b""
            self._truncated = False

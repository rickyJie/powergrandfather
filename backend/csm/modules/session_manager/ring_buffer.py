"""Fixed-capacity byte ring buffer for replaying recent PTY output."""
from __future__ import annotations

from threading import Lock

from csm.modules.session_manager.terminal_replay import (
    SYNC_BEGIN,
    compact_frames,
    safe_cut_index,
)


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
        self._lock = Lock()

    def write(self, data: bytes) -> None:
        if not data:
            return
        # A single payload larger than the ring can only contribute its tail.
        if len(data) >= self.capacity:
            data = data[-self.capacity:]
            with self._lock:
                self._compacted = data
                self._fresh = []
                self._fresh_size = 0
            return
        with self._lock:
            self._fresh.append(data)
            self._fresh_size += len(data)
            if len(self._compacted) + self._fresh_size > self._hard_cap:
                self._consolidate_locked()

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
            if len(blob) > self.capacity:
                blob = blob[safe_cut_index(blob, len(blob) - self.capacity):]
            return blob

    def size(self) -> int:
        return len(self._compacted) + self._fresh_size

    def clear(self) -> None:
        with self._lock:
            self._compacted = b""
            self._fresh = []
            self._fresh_size = 0

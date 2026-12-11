"""Liveness and current activity for the subagents a transcript spawned.

A subagent writes NOTHING into the transcript that launched it. Its records go
to `<project>/<parent_sid>/subagents/agent-<agentId>.jsonl`, so from the parent
side a 40-minute agent is a tool card that has already reported its result and
then says nothing for 40 minutes. This module reads the other file.

## What "still running" means, and why it is not a timeout

The obvious rule — "the file hasn't been touched in N seconds, so it stopped" —
does not work here, and the corpus says so plainly. Across 26273 inter-record
gaps in 342 local subagent transcripts the median gap is 1.0s, but 3.0% exceed
two minutes and the longest is 69 minutes, while agent lifetimes reach p90 78
minutes. Any N that avoids declaring a live agent dead is far too large to
detect a dead one.

So liveness is read structurally, from the tail of the transcript, in this
order (the first three are decided by the CALLER, which has the parent's
transcript and session row; this module owns the fourth):

  1. the parent's `<task-notification>` named this tool_use → done, and its
     `<status>` is the real outcome. Precise, but it arrives for only 123 of
     204 async launches, so it cannot be the only rule.
  2. this module reports `ended` (see below) → done.
  3. the parent session is no longer live → done, unreported.
  4. otherwise running, and `tool` is the tool_use nothing has answered yet.

`ended` is: the LAST record is an assistant message that carries text, carries
no tool_use, leaves no unanswered tool_use behind it, AND whose `stop_reason`
is terminal. Every one of those clauses was measured, because the obvious
subset of them is wrong:

  - without "no unanswered tool_use", a mid-run tail reads as finished half
    the time (166 of 327 random cut points).
  - with it but without `stop_reason`, still 10.5% — an agent that has just
    written a paragraph and not yet called its next tool is, structurally,
    indistinguishable from one that has written its final report. Waiting it
    out does not help either: those windows have a 1.4s median but a p90 of
    11.5s and a p99 of 236s.
  - `stop_reason` separates them almost perfectly. Of 327 true endings, 269
    are `end_turn` and 26 `stop_sequence`; of 2211 mid-run windows, 2122 are
    None and 84 `tool_use`, leaving 5 collisions. That is a 0.23% false
    "done", bought for a 9.8% false "running" (the 32 endings that carry no
    stop_reason at all) — which rules 1 and 3 above then clean up.

Trading a wrong "finished" for a late "finished" is deliberate. A card that
says done while the agent is still working is a lie the user acts on; a card
that is still spinning after the agent stopped corrects itself the moment the
notification lands or the session ends.

## …except that "late" was, for two of them, never

The paragraph above shipped, and the 9.8% promptly turned out to have no
cleanup at all. `subagents/` is CUMULATIVE for the life of the transcript: one
real session had 45 agent files going back eleven days, two of which ended
without a `stop_reason` and so were reported running — forever, because rule 1
never fired for them (only 123 of 204 async launches get a notification) and
rule 3 never fired either (the session was still very much alive; it is the
same JSONL across ten CSM rows, nine of them long exited). The phone showed a
permanent chip claiming two agents had been working for 287 hours.

The mistake was making the fallback a permanent STATE. It belongs on the
clock, and the corpus is unambiguous about where to put it. Of 29740
inter-record gaps, 70 exceed ten minutes; only 7 of those follow a tail that
already looks finished, and the longest of the 7 is 900s exactly. So:

  `looks finished` + quiet for `_QUIET_DONE_SEC` → done.

At a 15-minute threshold that is **0 false "done" across the whole corpus**;
20 minutes is the same number with margin over that 900s edge. It costs at
most 20 minutes of a stale spinner on the ~7% of agents that end without a
`stop_reason` (25 of 348 files), against the previous cost of forever.

Note this rule cannot use a bare "quiet for N" — that is the timeout ruled out
at the top, and it is still ruled out. The tail must ALSO look finished, which
is what excludes the 63 long gaps that are an agent sitting inside one slow
tool call.

That leaves one ending the clock cannot judge: an unanswered `tool_use` at the
tail (1 of 348 files), which is what claude being killed mid-call looks like.
No quiet period is safe there — a single Bash legitimately runs 69 minutes —
but a structural fact is: **a subagent is an in-process child of claude, so it
cannot outlive the process that spawned it**. An agent whose last write
predates the start of the currently-running session is therefore dead, exactly
and not heuristically. That is `alive_since`. It is safe against a session row
whose `started_at` is an adoption rather than a fork, because an agent that is
genuinely working writes again within seconds and flips straight back.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from csm.core.jsonl_lines import parse_complete_json_lines

log = logging.getLogger(__name__)

# `end_turn` and `stop_sequence` both mean the model stopped of its own accord.
# `tool_use` means it stopped to call something, and None means the record
# never carried one — 2122 of 2211 mid-run tails.
_TERMINAL_STOP_REASONS = frozenset({"end_turn", "stop_sequence"})

# How long a finished-LOOKING tail must stay quiet before it is believed
# without a `stop_reason`. 15 minutes already yields zero false endings over
# 29740 corpus gaps — the longest such gap is 900s exactly — so this is that
# boundary plus margin. See the module docstring.
_QUIET_DONE_SEC = 20 * 60

# Longest argument snippet shipped with the current tool. One line on a phone.
_ARG_CHARS = 80

# Same key priority the mobile tool card uses for its collapsed row, so the
# live progress line and the card it sits under describe a call identically.
_ARG_KEYS = (
    "file_path", "path", "command", "pattern", "query", "url", "prompt",
    "description", "name",
)


def subagents_dir(main_transcript: Path) -> Path:
    """`…/<project>/<sid>.jsonl` → `…/<project>/<sid>/subagents/`.

    Derived from the RESOLVED transcript path rather than recomputed from cwd:
    the project directory encoding is not fully deterministic (see
    `conversation_jsonl_path`), so recomputing it here would reintroduce
    exactly the guesswork that function exists to absorb.
    """
    return Path(main_transcript).with_suffix("") / "subagents"


# An agent id reaches us from a query string and is interpolated into a path,
# so it is validated rather than trusted. Real ids are 17 hex-ish chars
# (`a641ddee16d71a9f0`); the class is kept a little wider than that and the
# length capped, because guessing the generator's exact alphabet is how a
# legitimate id gets rejected after an upstream change.
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_agent_id(value: str) -> bool:
    return bool(_AGENT_ID_RE.match(value or ""))


def subagent_transcript(main_transcript: Path, agent_id: str) -> Path:
    if not is_agent_id(agent_id):
        raise ValueError(f"not a subagent id: {agent_id!r}")
    return subagents_dir(main_transcript) / f"agent-{agent_id}.jsonl"


def agent_id_from_filename(name: str) -> str | None:
    if not name.startswith("agent-") or not name.endswith(".jsonl"):
        return None
    return name[len("agent-"):-len(".jsonl")] or None


def _arg_preview(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, dict):
        return str(value)[:_ARG_CHARS]
    for k in _ARG_KEYS:
        v = value.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()[:_ARG_CHARS]
    for v in value.values():
        if isinstance(v, str) and v.strip():
            return v.strip()[:_ARG_CHARS]
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return str(v)
    return ""


def _epoch(ts: str) -> float | None:
    """Record timestamp -> epoch seconds, or None if it isn't one.

    Claude writes `...Z`, which `fromisoformat` only learned to read in 3.11;
    the replace keeps this honest on the version the project pins and below.
    """
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@dataclass
class _Cursor:
    """Incremental read state for one subagent transcript.

    Held across polls so a 200KB file (the local median; p90 582KB, max 1.6MB)
    is parsed once and then only its new bytes are. `pending` has to be carried
    for the same reason — whether a tool_use has been answered is not knowable
    from a tail read, and re-reading the whole file every 2s to find out is the
    cost this cursor exists to avoid.
    """
    offset: int = 0
    mtime_ns: int = 0
    size: int = 0
    pending: dict[str, str] = field(default_factory=dict)
    pending_arg: dict[str, str] = field(default_factory=dict)
    records: int = 0
    tools: int = 0
    started: str = ""
    updated: str = ""
    updated_at: float = 0.0
    ended: bool = False
    looks_done: bool = False
    last_text: str = ""

    def _is_ended(self, now: float, alive_since: float | None) -> bool:
        if self.ended:
            return True
        # Wall-clock, not the record timestamp, when the latter is unusable:
        # `updated_at` is 0.0 only for a file whose records carry no parseable
        # timestamp, and treating that as "quiet since the epoch" would report
        # every such agent finished on sight.
        last = self.updated_at or self.mtime_ns / 1e9
        if not last:
            return False
        if alive_since is not None and last < alive_since:
            return True
        return self.looks_done and (now - last) >= _QUIET_DONE_SEC

    def snapshot(
        self, agent_id: str, now: float = 0.0, alive_since: float | None = None
    ) -> dict[str, Any]:
        # The most recent unanswered call is what it is doing NOW; earlier
        # unanswered ones are a parallel batch whose first member already
        # describes the batch well enough for one line on a phone.
        tool_id = next(reversed(self.pending), "") if self.pending else ""
        ended = self._is_ended(now, alive_since)
        out: dict[str, Any] = {
            "agent_id": agent_id,
            "status": "ended" if ended else "running",
            "records": self.records,
            "tools": self.tools,
            "started": self.started,
            "updated": self.updated,
        }
        if tool_id:
            out["tool"] = self.pending[tool_id]
            arg = self.pending_arg.get(tool_id, "")
            if arg:
                out["tool_arg"] = arg
        if ended and self.last_text:
            out["last_text"] = self.last_text
        return out


def _absorb(cur: _Cursor, obj: dict[str, Any]) -> None:
    """Fold one record into the cursor."""
    cur.records += 1
    ts = obj.get("timestamp")
    if isinstance(ts, str) and ts:
        if not cur.started:
            cur.started = ts
        cur.updated = ts
        epoch = _epoch(ts)
        if epoch is not None:
            cur.updated_at = epoch
    msg = obj.get("message")
    if not isinstance(msg, dict):
        # `attachment` records carry no message and must not disturb the tail
        # verdict — but they DO advance `updated`, which is why this returns
        # after the timestamp rather than before it.
        return
    content = msg.get("content")
    blocks = content if isinstance(content, list) else []
    has_text = False
    has_tool_use = False
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        bt = blk.get("type")
        if bt == "tool_use":
            has_tool_use = True
            cur.tools += 1
            tool_id = blk.get("id")
            if isinstance(tool_id, str) and tool_id:
                cur.pending[tool_id] = str(blk.get("name") or "")
                arg = _arg_preview(blk.get("input"))
                if arg:
                    cur.pending_arg[tool_id] = arg
        elif bt == "tool_result":
            tool_id = blk.get("tool_use_id")
            if isinstance(tool_id, str):
                cur.pending.pop(tool_id, None)
                cur.pending_arg.pop(tool_id, None)
        elif bt == "text":
            text = blk.get("text")
            if isinstance(text, str) and text.strip():
                has_text = True
                if msg.get("role") == "assistant":
                    cur.last_text = text.strip()[:400]
    # Split deliberately. `looks_done` is the shape alone, which on its own
    # misreads a mid-run pause as an ending 10.5% of the time — so it is only
    # ever trusted after a quiet period. `ended` adds `stop_reason` and is
    # trusted immediately.
    cur.looks_done = (
        msg.get("role") == "assistant"
        and has_text
        and not has_tool_use
        and not cur.pending
    )
    cur.ended = cur.looks_done and msg.get("stop_reason") in _TERMINAL_STOP_REASONS


class SubagentProber:
    """Stateful reader over one session's `subagents/` directory."""

    def __init__(self, directory: Path, alive_since: float | None = None):
        self._dir = Path(directory)
        self._cursors: dict[str, _Cursor] = {}
        self._alive_since = alive_since
        self._last: dict[str, dict[str, Any]] | None = None

    def scan(self) -> dict[str, dict[str, Any]] | None:
        """Current state of every subagent, or None if it is what was last returned.

        Blocking I/O + CPU. Returning None rather than an unchanged map is what
        keeps an idle session from pushing a frame every two seconds down a
        tunnel that has better things to do.

        The comparison is against the map last RETURNED, not against whether
        any file moved. Two states change with no write behind them: the quiet
        period elapsing, and the caller's `alive_since`; a mtime-only test
        would never emit either. It also stops a deleted transcript from
        re-emitting the same map on every single tick forever.
        """
        try:
            entries = list(os.scandir(self._dir))
        except OSError:
            # No subagents directory: the overwhelmingly common case, and not
            # an error — most sessions never launch one.
            return None
        listed: set[str] = set()
        for entry in entries:
            agent_id = agent_id_from_filename(entry.name)
            if agent_id is None:
                continue
            listed.add(agent_id)
            try:
                st = entry.stat()
            except OSError:
                # Present but unreadable this tick: keep whatever is known
                # about it rather than pruning on a transient failure.
                continue
            cur = self._cursors.get(agent_id)
            if cur is None:
                cur = self._cursors[agent_id] = _Cursor()
            elif (st.st_mtime_ns, st.st_size) == (cur.mtime_ns, cur.size):
                continue
            cur.mtime_ns, cur.size = st.st_mtime_ns, st.st_size
            if st.st_size < cur.offset:
                # Rewritten shorter — re-read from scratch rather than trust an
                # offset into bytes that no longer exist.
                self._cursors[agent_id] = cur = _Cursor(
                    mtime_ns=st.st_mtime_ns, size=st.st_size
                )
            self._read_into(entry.path, cur)
        for gone in set(self._cursors) - listed:
            del self._cursors[gone]
        now = time.time()
        state = {
            aid: cur.snapshot(aid, now, self._alive_since)
            for aid, cur in self._cursors.items()
        }
        if state == self._last:
            return None
        self._last = state
        return state

    def _read_into(self, path: str, cur: _Cursor) -> None:
        try:
            with open(path, "rb") as fh:
                fh.seek(cur.offset)
                buf = fh.read()
        except OSError:
            return
        if not buf:
            return
        parsed = parse_complete_json_lines(buf, cur.offset)
        for line in parsed.lines:
            if isinstance(line.obj, dict):
                _absorb(cur, line.obj)
        cur.offset = parsed.last_complete_end


ChangeHandler = Callable[[dict[str, dict[str, Any]]], Awaitable[None]]


class SubagentProgressPoller:
    """Polls one session's subagents and calls `on_change` when something moved.

    Poll rather than inotify, deliberately. These files are written more or less
    continuously while an agent works (median inter-record gap 1.0s), so a
    watcher would fire about as often as a 2s tick and buy sub-second latency
    that nobody can perceive on a progress line — while adding a second watcher
    lifecycle to get wrong next to `JsonlFastTail`'s. The tick itself is one
    `scandir` plus a `stat` per file, and files that did not change are not read.
    """

    def __init__(
        self,
        directory: Path,
        on_change: ChangeHandler,
        interval_sec: float = 2.0,
        alive_since: float | None = None,
    ):
        self._prober = SubagentProber(directory, alive_since)
        self._on_change = on_change
        self._interval = interval_sec
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="subagent-progress")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(self._task, timeout=2.0)
        except (TimeoutError, asyncio.CancelledError):
            self._task.cancel()
        self._task = None

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                # Off the event loop: this reads files, and the whole point of
                # `jsonl_fast_tail`'s to_thread was that parsing on the loop
                # starves heartbeats and manufactures false disconnects.
                state = await asyncio.to_thread(self._prober.scan)
                if state:
                    await self._on_change(state)
            except Exception:
                log.exception("subagent progress scan failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            except TimeoutError:
                pass

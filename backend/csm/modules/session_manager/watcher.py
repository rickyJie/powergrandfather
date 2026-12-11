"""SessionWatcher — push session-row changes to attached clients.

WHY THIS OBSERVES THE RESULT AND NOT THE CAUSE
----------------------------------------------
`Session.status` and `Session.current_tool` are assigned from ~27 places
across four modules: `api/hooks.py`, `core/event_stream.py`,
`modules/session_manager/manager.py` and `api/sessions.py`. Emitting a
notification at each write site would be a rule every future write has to
remember, and the two fields users notice most — `current_tool` and
`waiting_auth` — are written by the HTTP **hook** path, which never goes
through EventStream, so subscribing to EventStream would silently miss them.

Diffing the rows cannot miss a write, no matter who made it or how.

WHY SERVER-SIDE POLLING IS NOT THE THING IT LOOKS LIKE
-----------------------------------------------------
Before this existed, the phone's session list was fetched exactly once (the
drawer's `onMounted`, inside a `van-popup` that never unmounts) and the chat
header's status came from a single `GET /api/sessions/{sid}` per session
switch — so "running" was frozen from the moment you opened a session until
you left it and came back. The obvious fix, a client-side poll, puts a
request on the tunnel every tick whether or not anything changed.

This runs the loop once, against a local SQLite file that never crosses the
tunnel, and puts bytes on the wire only when a row actually differs. An idle
console is silent. Single-instance `flock` (see `csm.core.single_instance`)
guarantees exactly one process is doing it.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import or_, select

from csm.api._serialize import iso_utc
from csm.models import Session
from csm.models.session import SessionStatus

log = logging.getLogger(__name__)

# Statuses where the backend still holds a live PTY. Mirrors the mobile
# store's LIVE set and `list_sessions`' live_states — these are the rows worth
# watching, because a terminal row only changes when a user acts on it and
# that action already returns the updated row over HTTP.
_LIVE: tuple[SessionStatus, ...] = (
    SessionStatus.STARTING,
    SessionStatus.RUNNING,
    SessionStatus.IDLE,
    SessionStatus.WAITING_INPUT,
    SessionStatus.WAITING_AUTH,
)

# Columns that change during a session's life AND that some UI renders.
# The diff key is built from exactly these, so adding one here is all it
# takes to make a new field live.
_VOLATILE: tuple[str, ...] = (
    "status",
    "current_tool",
    "last_activity_ts",
    "last_assistant_msg",
    "unread_count",
    "title",
    "title_manual",
    "pid",
    "ended_at",
    "exit_code",
    "external_session_id",
    "rollout_path",
    "superseded_by",
    "archived_at",
    "session_project_id",
    "pinned",
    "manual_unread",
    "highlighted",
)

# Constant for the life of the row, but carried anyway so a push for a session
# the client has never seen (one spawned from the desktop while the phone was
# open) is a usable row rather than an unmergeable fragment.
_IDENTITY: tuple[str, ...] = ("type", "cwd", "agent", "launcher", "started_at")


def push_payload(row: Session) -> dict[str, Any]:
    """The wire shape of one changed row: a PARTIAL row, merged client-side.

    Deliberately NOT `_serialize()`. That also reports `jsonl_present`, which
    costs a `stat()` per row and is hardcoded `False` for every agent but
    claude — pushing it would overwrite a correct `True` from the list
    endpoint and hide the Resume button on a session that can resume fine.
    Because the client merges, a field this frame omits keeps whatever the
    detail GET established.
    """
    out: dict[str, Any] = {"id": row.id}
    for field in _IDENTITY + _VOLATILE:
        value = getattr(row, field, None)
        if hasattr(value, "value"):  # SAEnum -> wire string
            value = value.value
        elif hasattr(value, "isoformat"):
            value = iso_utc(value)
        out[field] = value
    # `backend` is the deprecated alias for `agent`; echoed for the same
    # one-release compat window `_serialize` honours.
    out["backend"] = out.get("agent")
    binding = getattr(row, "runtime_binding", None)
    if binding is not None:
        out["runtime"] = {
            "binding_id": binding.id,
            "conversation_id": binding.conversation_id,
            "runtime_epoch": binding.runtime_epoch,
            "profile_id": binding.profile_id,
            "profile_schema_version": binding.profile_schema_version,
            "control": binding.control_kind,
            "events": binding.event_kind,
            "protocol_version": binding.protocol_version,
            "features": list(binding.feature_snapshot or []),
        }
    return out


def _snapshot(row: Session) -> tuple[Any, ...]:
    """Change key. Only `_VOLATILE` — identity fields can't change."""
    return tuple(getattr(row, field, None) for field in _VOLATILE)


class SessionWatcher:
    """Diff live session rows on a timer and fan out the ones that changed."""

    def __init__(self, sessionmaker, sink, tick_interval_sec: float = 1.0) -> None:
        self._sm = sessionmaker
        self._sink = sink
        self._interval = tick_interval_sec
        self._task: asyncio.Task | None = None
        # sid -> last-seen change key. Also the "who am I still tracking" set:
        # a row is dropped once its terminal state has been pushed, which is
        # what keeps the query scoped to live rows instead of growing forever.
        self._prev: dict[str, tuple[Any, ...]] = {}

    async def start(self) -> None:
        if self._task is not None:
            return
        # Prime from the current rows WITHOUT pushing. Otherwise the first tick
        # after every boot broadcasts every live session as "changed", which is
        # noise the client already has from its list fetch.
        try:
            await self._collect(prime=True)
        except Exception:
            log.exception("session watcher: priming failed; starting anyway")
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("session watcher: task raised on stop")
        self._task = None

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                changed = await self._collect()
            except asyncio.CancelledError:
                raise
            except Exception:
                # A transient DB error must not kill the watcher — that would
                # silently take the whole console back to frozen statuses with
                # nothing on screen to say so.
                log.exception("session watcher tick failed")
                continue
            if changed:
                await self._sink.send({"type": "session.updated", "sessions": changed})

    async def _collect(self, *, prime: bool = False) -> list[dict[str, Any]]:
        """One diff pass. Returns the payloads for rows that changed."""
        async with self._sm() as db:
            # Live rows, PLUS anything we were already tracking — a session
            # that just ended has left the live set, and dropping it from the
            # query here is precisely how the client would never learn it
            # ended. SQLAlchemy renders an empty `IN ()` safely.
            stmt = select(Session).where(
                or_(
                    Session.status.in_(_LIVE),
                    Session.id.in_(list(self._prev.keys())),
                )
            )
            rows = list((await db.execute(stmt)).scalars().all())

        changed: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            seen.add(row.id)
            key = _snapshot(row)
            if self._prev.get(row.id) == key:
                continue
            self._prev[row.id] = key
            if not prime:
                changed.append(push_payload(row))
            if row.status not in _LIVE:
                # Terminal state recorded (and pushed). Stop tracking so the
                # next query is live-scoped again. A resume creates a NEW row,
                # so this one has nothing further to say.
                self._prev.pop(row.id, None)
        # Tracked but not returned by the query = hard-deleted. Just stop
        # tracking: the client that deleted it already dropped its own copy,
        # and inventing a `deleted` frame we cannot exercise would be a
        # contract nobody tests.
        for gone in set(self._prev) - seen:
            self._prev.pop(gone, None)
        return changed

    async def snapshot(self) -> list[dict[str, Any]]:
        """Every live row, as push payloads — sent to a client on connect.

        Closes the reconnect gap: a socket that was down for two minutes missed
        every tick in between, and without this the client would sit on stale
        rows until something else happened to change.
        """
        async with self._sm() as db:
            stmt = select(Session).where(Session.status.in_(_LIVE))
            rows = list((await db.execute(stmt)).scalars().all())
        return [push_payload(row) for row in rows]

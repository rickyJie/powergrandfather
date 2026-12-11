"""Read OpenCode's native SQLite messages without touching its database.

OpenCode 1.x uses message updates. OpenCode 2.x appends a successful idle
record when a turn completes, after the assistant reply. Both cursors use
time and rowid to distinguish timestamps that tie. On first attachment we
skip history. All IO runs in EventStream's adapter worker thread.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from csm.backends.opencode.identity import ROUTE_GRACE_MS
from csm.core.events import Event, EventType

_V2_CURSOR = "opencode-v2"


class OpenCodeEvents:
    def __init__(self, path: Path | None = None):
        self.path = path or Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "opencode/opencode.db"
        self.cursor: tuple[int, int] | None = None
        self._v2 = False
        self._baseline = 0
        self._completed: set[str] = set()
        self._users: set[str] = set()

    def snapshot(self):
        if self.cursor is None:
            return {}
        state = {"offset": self.cursor[0], "mtime": self.cursor[1]}
        if self._v2:
            state["session_id"] = _V2_CURSOR
        return {str(self.path): state}

    def restore(self, snap):
        state = snap.get(str(self.path))
        if state:
            self.cursor = (int(state["offset"]), int(state["mtime"]))
            self._baseline = self.cursor[0]
            self._v2 = state.get("session_id") == _V2_CURSOR

    def scan(self):
        if not self.path.is_file():
            return []
        events = []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            v2 = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_v2'").fetchone() is not None
            if v2 != self._v2:
                self.cursor = None  # 1.x and 2.x cursors track different tables.
                self._v2 = v2
                self._users.clear()
                self._completed.clear()
            if v2:
                return self._scan_v2(db)
            if self.cursor is None:
                row = db.execute("SELECT time_updated, rowid FROM message ORDER BY time_updated DESC, rowid DESC LIMIT 1").fetchone()
                self.cursor = tuple(row) if row else (0, 0)
                self._baseline = self.cursor[0]
                return []
            rows = db.execute(
                "SELECT m.rowid, m.time_updated, m.id, m.session_id, m.data, s.directory "
                "FROM message m JOIN session s ON s.id=m.session_id "
                "WHERE m.time_updated > ? OR (m.time_updated = ? AND m.rowid > ?) "
                "ORDER BY m.time_updated, m.rowid LIMIT 512",
                (self.cursor[0], self.cursor[0], self.cursor[1]),
            ).fetchall()
            for rowid, updated, message_id, session_id, raw, directory in rows:
                try:
                    data = json.loads(raw)
                    role = data.get("role")
                    completed = data.get("time", {}).get("completed")
                    payload = {"agent": "opencode", "native_store": True, "message_id": message_id,
                               "turn_id": message_id if role == "user" else data.get("parentID")}
                    if role == "user":
                        # Later metadata changes must not restart an old turn.
                        if data.get("time", {}).get("created", updated) < self._baseline or message_id in self._users:
                            continue
                        self._users.add(message_id)
                        kind = EventType.MESSAGE_USER_SENT
                    elif role == "assistant" and completed and data.get("finish") not in (None, "tool-calls", "unknown"):
                        if completed < self._baseline or message_id in self._completed or data.get("error"):
                            continue
                        parts = db.execute("SELECT data FROM part WHERE message_id=? ORDER BY time_created, id", (message_id,)).fetchall()
                        texts = []
                        for (part_raw,) in parts:
                            part = json.loads(part_raw)
                            if part.get("type") == "text" and not part.get("synthetic"):
                                texts.append(part.get("text", ""))
                        payload["assistant_text"] = "\n".join(texts)
                        kind = EventType.MESSAGE_ASSISTANT_DONE
                        self._completed.add(message_id)
                        if len(self._completed) > 4096:
                            self._completed = {message_id}
                    else:
                        continue
                    events.append(Event(type=kind, ts=datetime.fromtimestamp(updated / 1000, UTC),
                                        session_id=session_id, project_path=directory,
                                        payload=payload, source_offset=rowid))
                except (ValueError, TypeError, AttributeError):
                    # A malformed native message must not prevent other turns.
                    continue
                finally:
                    self.cursor = (updated, rowid)
        return events

    def _scan_v2(self, db):
        if self.cursor is None:
            row = db.execute("SELECT time_created, rowid FROM session_message ORDER BY time_created DESC, rowid DESC LIMIT 1").fetchone()
            self.cursor = tuple(row) if row else (0, 0)
            return []
        created, rowid = self.cursor
        rows = db.execute(
            "SELECT m.rowid, m.time_created, m.id, m.session_id, m.type, m.seq, m.data, s.directory "
            "FROM session_message m JOIN session_v2 s ON s.id=m.session_id "
            "WHERE m.time_created >= ? AND (m.time_created > ? OR m.rowid > ?) "
            "AND m.time_created <= ? "
            "AND m.type IN ('user', 'idle') ORDER BY m.time_created, m.rowid LIMIT 512",
            (created, created, rowid, time.time_ns() // 1_000_000 - ROUTE_GRACE_MS),
        ).fetchall()
        events = []
        for rowid, created, message_id, native, kind, seq, raw, cwd in rows:
            try:
                payload = {"agent": "opencode", "native_store": True, "message_id": message_id}
                if kind == "user":
                    event_type = EventType.MESSAGE_USER_SENT
                    payload["turn_id"] = message_id
                else:
                    if json.loads(raw).get("outcome") != "succeeded":
                        continue
                    completed = self._v2_reply(db, native, seq)
                    if completed is None:
                        continue
                    event_type = EventType.MESSAGE_ASSISTANT_DONE
                    payload["turn_id"], payload["assistant_text"] = completed
                events.append(Event(type=event_type, ts=datetime.fromtimestamp(created / 1000, UTC),
                                    session_id=native, project_path=cwd, payload=payload, source_offset=rowid))
            except (ValueError, TypeError, AttributeError):
                continue
            finally:
                self.cursor = (created, rowid)
        return events

    @staticmethod
    def _v2_reply(db, native, idle_seq):
        turn = db.execute("SELECT seq, id FROM session_message WHERE session_id=? AND type='user' "
                          "AND seq<? ORDER BY seq DESC LIMIT 1", (native, idle_seq)).fetchone()
        if turn is None:
            return None
        prior_idle = db.execute("SELECT 1 FROM session_message WHERE session_id=? AND type='idle' "
                                "AND seq>? AND seq<? AND json_valid(data) "
                                "AND json_extract(data, '$.outcome')='succeeded' LIMIT 1",
                                (native, turn[0], idle_seq)).fetchone()
        if prior_idle:
            return None
        reply = db.execute("SELECT data FROM session_message WHERE session_id=? AND type='assistant' "
                           "AND seq>? AND seq<? ORDER BY seq DESC LIMIT 1",
                           (native, turn[0], idle_seq)).fetchone()
        if reply is None:
            return None
        message = json.loads(reply[0])
        if message.get("error") or message.get("finish") in (None, "tool-calls", "unknown", "error"):
            return None
        text = "\n".join(part.get("text", "") for part in message.get("content", [])
                         if part.get("type") == "text" and not part.get("synthetic"))
        return turn[1], text

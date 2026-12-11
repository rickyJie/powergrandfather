"""Read-only native history projection for the mobile message stream.

All SQLite work runs in the caller's worker thread. Native IDs and cwd must
both match; never adopt another conversation from the same directory.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path


def _text(parts):
    return "\n".join(p.get("text", "") for p in parts
                     if isinstance(p, dict) and p.get("type") == "text" and not p.get("synthetic"))


def _events(message_id, role, data, parts, created):
    ts = datetime.fromtimestamp(created / 1000, UTC).isoformat()
    result = []
    if role == "user":
        text = _text(parts)
        if text:
            result.append({"type": "user_message", "ts": ts, "text": text})
        return result
    if role != "assistant":
        return result
    for index, part in enumerate(parts):
        if not isinstance(part, dict) or part.get("synthetic"):
            continue
        kind = part.get("type")
        if kind == "text" and part.get("text"):
            result.append({"type": "assistant_text", "ts": ts, "text": part["text"]})
        elif kind == "tool":
            state = part.get("state") or {}
            tool_id = part.get("callID") or part.get("id") or f"{message_id}:{index}"
            result.append({"type": "tool_use_start", "ts": ts, "tool_id": tool_id,
                           "tool": part.get("name") or part.get("tool") or "tool",
                           "input": state.get("input", {})})
            if state.get("status") in {"completed", "error", "failed", "cancelled"}:
                output = state.get("output") or _text(state.get("content") or []) or state.get("error", "")
                if not isinstance(output, str):
                    output = json.dumps(output, ensure_ascii=False)
                result.append({"type": "tool_use_result", "ts": ts, "tool_id": tool_id,
                               "ok": state.get("status") == "completed", "preview": output[:4000]})
    if data.get("error"):
        result.append({"type": "system_note", "ts": ts, "level": "warning",
                       "text": str(data["error"])[:4000]})
    return result


class OpenCodeHistory:
    def __init__(self, native: str, cwd: str, path: Path | None = None):
        self.native = native
        self.cwd = cwd
        self.path = path or Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "opencode/opencode.db"
        self.stamp = 0
        self.messages = {}
        self.signature = None

    def refresh(self):
        if not self.path.is_file():
            return [], False
        changed = False
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("BEGIN")
            v2 = db.execute("SELECT 1 FROM sqlite_master WHERE name='session_v2' AND type='table'").fetchone()
            table = "session_v2" if v2 else "session"
            session = db.execute(f"SELECT directory FROM {table} WHERE id=?", (self.native,)).fetchone()
            if not session or os.path.realpath(session[0]) != os.path.realpath(self.cwd):
                raise ValueError("OpenCode history does not match this session and working directory")
            if v2:
                # Re-read ties: a streaming update can share a millisecond with
                # the previous poll. Unchanged rows do not trigger a replay.
                rows = db.execute("SELECT id, seq, time_created, time_updated, type, data "
                                  "FROM session_message WHERE session_id=? AND time_updated>=? "
                                  "ORDER BY seq", (self.native, self.stamp)).fetchall()
                for mid, seq, created, updated, role, raw in rows:
                    self.stamp = max(self.stamp, updated)
                    previous = self.messages.get(mid)
                    if previous and previous[1] == raw:
                        continue
                    data = json.loads(raw)
                    self.messages[mid] = (seq, raw, _events(mid, role, data, data.get("content", []), created))
                    changed = True
                count = db.execute("SELECT COUNT(*) FROM session_message WHERE session_id=?", (self.native,)).fetchone()[0]
                if len(self.messages) > count:
                    present = {item[0] for item in db.execute("SELECT id FROM session_message WHERE session_id=?", (self.native,))}
                    self.messages = {mid: value for mid, value in self.messages.items() if mid in present}
                    changed = True
            else:
                signature = db.execute("SELECT COUNT(*), MAX(time_updated), SUM(time_updated) "
                                       "FROM part WHERE session_id=?", (self.native,)).fetchone()
                message_signature = db.execute("SELECT COUNT(*), MAX(time_updated), SUM(time_updated) "
                                               "FROM message WHERE session_id=?", (self.native,)).fetchone()
                if (signature, message_signature) != self.signature:
                    self.signature = (signature, message_signature)
                    self.messages.clear()
                    for mid, created, raw in db.execute("SELECT id, time_created, data FROM message "
                                                       "WHERE session_id=? ORDER BY time_created, rowid", (self.native,)):
                        data = json.loads(raw)
                        parts = [json.loads(p[0]) for p in db.execute("SELECT data FROM part WHERE message_id=? "
                                                                    "ORDER BY time_created, id", (mid,))]
                        self.messages[mid] = (created, raw, _events(mid, data.get("role"), data, parts, created))
                    changed = True
        events = [event for value in sorted(self.messages.values(), key=lambda item: item[0]) for event in value[2]]
        return events, changed

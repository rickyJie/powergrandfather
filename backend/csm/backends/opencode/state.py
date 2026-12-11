"""Read-only process/run ownership and current native execution state.

OpenCode's argv retains the initial --session after an in-TUI switch. In 2.x
the terminal observer reports its selected session with a process stamp. In
1.x, require a unique boot-time and initial-ID match before following a run
in the structured log. IO is performed in the adapter worker thread.
"""
from __future__ import annotations

import base64
import json
import os
import shlex
import sqlite3
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from csm.backends.opencode.identity import read_identity


def process_start(pid: int) -> float | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        boot = next(line.split()[1] for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime "))
        return int(boot) + int(stat[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


class OpenCodeState:
    def __init__(self, database: Path):
        self.database = database
        self.log = database.parent / "log/opencode.log"
        self._offset = 0
        self._inode = None
        self._runs: dict[str, dict] = {}

    def _v2_runtime(self, directories):
        """Read the shared 2.x server, never infer busy state from PTY output.

        Only contact the local server recorded by OpenCode itself. Its PID is
        checked against /api/info so stale service receipts cannot mark a
        conversation idle after a server restart or a port reuse.
        """
        try:
            root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
            receipt = json.loads((root / "opencode/service.json").read_text())
            url = receipt["url"]
            parsed = urlsplit(url)
            if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                    or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or parsed.path not in {"", "/"}):
                return None
            if process_start(receipt["pid"]) is None:
                return None
            opener = build_opener(ProxyHandler({}))
            token = base64.b64encode(f'opencode:{receipt["password"]}'.encode()).decode()

            def get(path):
                request = Request(url.rstrip("/") + path, headers={
                    "Authorization": "Basic " + token, "Accept": "application/json"})
                with opener.open(request, timeout=1) as response:
                    return json.load(response)

            info = get("/api/info")
            if info.get("pid") != receipt["pid"] or not str(info.get("version", "")).startswith("2."):
                return None
            active = get("/api/session/active")["data"]
            if not isinstance(active, dict) or any(
                not isinstance(value, dict) or value.get("type") != "running" for value in active.values()
            ):
                return None
            permissions = set()
            for directory in directories:
                pending = get("/api/permission/request?" + urlencode({"location[directory]": directory}))["data"]
                if not isinstance(pending, list):
                    return None
                permissions.update(item["sessionID"] for item in pending)
            return {"active": active, "permissions": permissions, "pid": receipt["pid"]}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            # API unavailability is unknown, not evidence of idle.
            return None

    def _shares_v2_service(self, owner, runtime):
        # The shared service only describes default-service clients.
        args = Path(f'/proc/{owner["pid"]}/cmdline').read_bytes().decode().split("\0")
        if any(arg == "--standalone" or arg == "--server" or arg.startswith("--server=") for arg in args):
            return False
        return Path(f'/proc/{owner["pid"]}/exe').resolve() == Path(f'/proc/{runtime["pid"]}/exe').resolve()

    def _v2_state(self, db, owner, started, runtime):
        if runtime is None:
            return None
        try:
            if not self._shares_v2_service(owner, runtime):
                return None
            native = owner["native"]
            cwd = os.path.realpath(owner["cwd"])
            query = "SELECT directory, time_updated, parent_id FROM session_v2 WHERE id=?"
            session = db.execute(query, (native,)).fetchone()
            selected_at = None
            receipt = read_identity(self.database, owner)
            if receipt:
                candidate, observed = receipt
                selected = session if candidate == native else db.execute(query, (candidate,)).fetchone()
                if selected and os.path.realpath(selected[0]) == cwd and (candidate == native or selected[2] is None):
                    native, session, selected_at = candidate, selected, observed
            if not session or os.path.realpath(session[0]) != cwd:
                return None
            status = "running" if native in runtime["active"] else "idle"
            tool = None
            if native in runtime["permissions"]:
                status = "waiting_auth"
            elif status == "running":
                row = db.execute("SELECT data FROM session_message WHERE session_id=? "
                                 "ORDER BY seq DESC LIMIT 1", (native,)).fetchone()
                if row:
                    message = json.loads(row[0])
                    for part in message.get("content", []):
                        if part.get("type") == "tool" and part.get("state", {}).get("status") in {"pending", "running", "streaming"}:
                            tool = part.get("name")
                            if tool == "question":
                                status = "waiting_input"
            return {**owner, "native": native, "selected_at": selected_at,
                    "process_start": started, "status": status, "tool": tool, "updated": session[1]}
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    def _read_runs(self):
        try:
            stat = self.log.stat()
            inode = (stat.st_dev, stat.st_ino)
            if inode != self._inode or stat.st_size < self._offset:
                self._offset = 0
                self._runs.clear()
            self._inode = inode
            with self.log.open("rb") as source:
                source.seek(self._offset)
                for raw in source:
                    if not raw.endswith(b"\n"):
                        break
                    self._offset = source.tell()
                    if b'creating instance' not in raw and not (b'message=stream ' in raw and b'small=false' in raw and b'mode=primary' in raw):
                        continue
                    try:
                        fields = dict(token.split("=", 1) for token in shlex.split(raw.decode()) if "=" in token)
                        run = fields["run"]
                        ts = datetime.fromisoformat(fields["timestamp"].replace("Z", "+00:00")).timestamp()
                        if fields.get("message") == "creating instance":
                            self._runs[run] = {"boot": ts, "directory": fields.get("directory"), "ids": set()}
                        elif run in self._runs:
                            native = fields["session.id"]
                            self._runs[run]["ids"].add(native)
                            self._runs[run].update(native=native, observed=ts)
                    except (ValueError, KeyError, UnicodeError):
                        continue
        except OSError:
            pass

    def scan(self, owners: list[dict]) -> list[dict]:
        result = []
        if not self.database.is_file():
            return result
        with sqlite3.connect(self.database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1) as db:
            v2 = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_v2'").fetchone()
            if not v2:
                self._read_runs()
            runtime = self._v2_runtime({owner["cwd"] for owner in owners}) if v2 and owners else None
            for owner in owners:
                started = process_start(owner["pid"])
                if started is None or abs(started - owner["started"]) > 10:
                    continue  # exited/reused PID
                if v2:
                    state = self._v2_state(db, owner, started, runtime)
                    if state is not None:
                        result.append(state)
                    continue
                native = owner["native"]
                matches = [r for r in self._runs.values()
                           if 0 <= r["boot"] - started <= 10
                           and r["directory"] == owner["cwd"] and native in r["ids"]]
                if len(matches) > 1:
                    continue
                if matches:
                    candidate = matches[0]["native"]
                    # A plugin may log a child as primary; parent_id is the
                    # authoritative scope check. Fail closed on older schemas.
                    try:
                        root = db.execute("SELECT parent_id, directory FROM session WHERE id=?", (candidate,)).fetchone()
                    except sqlite3.OperationalError:
                        root = None
                    if root is not None and root[0] is None and root[1] == owner["cwd"]:
                        native = candidate
                row = db.execute(
                    "SELECT id, time_updated, data FROM message WHERE session_id=? "
                    "ORDER BY json_extract(data, '$.time.created') DESC, rowid DESC LIMIT 1", (native,),
                ).fetchone()
                if row is None:
                    continue
                try:
                    message = json.loads(row[2])
                    status = "running"
                    if message.get("role") == "assistant" and message.get("time", {}).get("completed") and message.get("finish") != "tool-calls":
                        status = "idle"
                    tool = None
                    for (raw,) in db.execute("SELECT data FROM part WHERE message_id=? ORDER BY time_created, id", (row[0],)):
                        part = json.loads(raw)
                        if part.get("type") == "tool" and part.get("state", {}).get("status") in {"running", "pending"}:
                            tool = part.get("tool")
                            status = "waiting_input" if tool == "question" else "running"
                    result.append({**owner, "native": native, "process_start": started,
                                   "status": status, "tool": tool, "updated": row[1]})
                except (ValueError, TypeError, AttributeError):
                    continue
        return result

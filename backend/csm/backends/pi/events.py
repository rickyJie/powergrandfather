"""Read process-scoped Pi extension events with restart-safe replay cursors."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from uuid import UUID

from csm.adapters.jsonl_tail import JsonlTailer
from csm.core.events import Event, EventType
from csm.utils.process_identity import process_start, process_ticks


class PiEvents:
    def __init__(self, root):
        self.root = root
        self.tailer = JsonlTailer(root)
        self.tailer.restore({str(p): {"offset": p.stat().st_size, "mtime": p.stat().st_mtime}
                             for p in root.glob("*.jsonl")})

    def snapshot(self):
        return self.tailer.snapshot()

    def restore(self, snap):
        self.tailer.restore(snap)

    @staticmethod
    def last_record(path):
        with path.open("rb") as source:
            # Covers the observer's 16k text limit even after JSON escaping.
            source.seek(max(0, os.fstat(source.fileno()).st_size - 256 * 1024))
            raw = source.read()
        lines = raw.splitlines()
        if not raw.endswith(b"\n"):
            lines = lines[:-1]
        data = json.loads(lines[-1])
        if not isinstance(data, dict):
            raise ValueError("Pi observer record must be an object")
        return data

    def history_paths(self, native):
        paths = set()
        for path in self.root.glob("*.jsonl"):
            try:
                record = self.last_record(path)
                if record.get("native") == native and record.get("session_file"):
                    candidate = Path(record["session_file"])
                    if candidate.is_absolute() and candidate.is_file():
                        paths.add(candidate.resolve())
            except (OSError, ValueError, KeyError, IndexError, TypeError):
                continue
        return paths

    def _state(self, owner):
        try:
            data = self.last_record(self.root / f'{owner["id"]}.jsonl')
            started = process_start(owner["pid"])
            if (started is None or abs(started - owner["started"]) > 10
                    or data["managed"] != owner["id"] or data["pid"] != owner["pid"]
                    or data["start_ticks"] != process_ticks(owner["pid"])
                    or os.path.realpath(data["cwd"]) != os.path.realpath(owner["cwd"])
                    or str(UUID(data["native"])) != data["native"]
                    or data["status"] not in {"idle", "running", "waiting_input", "waiting_auth"}):
                return None
            return {**owner, "native": data["native"], "process_start": started,
                    "start_ticks": data["start_ticks"], "status": data["status"], "tool": data.get("tool")}
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return None

    def scan(self, owners):
        states = {owner["id"]: state for owner in owners if (state := self._state(owner))}
        events = []
        for record in self.tailer.scan_once():
            data = record.obj
            if not isinstance(data, dict):
                continue
            state = states.get(data.get("managed"))
            if (not state or data.get("native") != state["native"] or data.get("pid") != state["pid"]
                    or data.get("start_ticks") != state["start_ticks"]):
                continue
            kind = {"agent_start": EventType.SESSION_TURN_STARTED,
                    "tool": EventType.SESSION_TOOL_PROGRESS,
                    "agent_end": EventType.MESSAGE_ASSISTANT_DONE}.get(data.get("event"))
            if kind is None:
                continue
            try:
                events.append(Event(type=kind, ts=datetime.fromisoformat(data["ts"]),
                                    session_id=state["native"], project_path=state["cwd"],
                                    payload={"agent": "pi", "native_store": True, "_pi_owner": state,
                                             "turn_id": data.get("turn_id"), "tool_name": data.get("tool"),
                                             "aborted": bool(data.get("aborted")),
                                             "assistant_text": "" if data.get("aborted") else data.get("assistant_text", "")}))
            except (ValueError, KeyError, TypeError):
                continue
        for state in states.values():
            events.append(Event(type=EventType.SESSION_TOOL_PROGRESS, ts=datetime.now().astimezone(),
                                session_id=state["native"], project_path=state["cwd"],
                                payload={"agent": "pi", "native_store": True, "pi_state": state}))
        return events

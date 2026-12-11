"""Mobile, read-only history on the existing session messages WS contract."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time

from starlette.websockets import WebSocketDisconnect

from csm.backends.opencode.history import OpenCodeHistory


async def stream_history(ws, mgr, row):
    reader = OpenCodeHistory(row.external_session_id, row.cwd)
    events = []
    previous_events = []
    first = None
    last_status = None
    next_poll = 0.0
    try:
        while True:
            if time.monotonic() >= next_poll:
                fresh = await mgr.get_session(row.id)
                if fresh is None:
                    await ws.close(code=4404)
                    return
                if fresh.external_session_id != reader.native:
                    reader = OpenCodeHistory(fresh.external_session_id, fresh.cwd)
                    first = None
                    last_status = None
                events, changed = await asyncio.to_thread(reader.refresh)
                status = fresh.status.value
                if status != last_status:
                    await ws.send_json({"type": "session_status", "status": status,
                                        "external_session_id": reader.native, "jsonl_path": "",
                                        "pending_choice": None})
                    last_status = status
                if first is None or changed:
                    initial = first is None
                    first = max(0, len(events) - 400) if first is None else min(first, len(events))
                    nodes = [{"i": i, "text": event.get("text", "")[:90], "ts": event["ts"]}
                             for i, event in enumerate(events) if event["type"] == "user_message"][-2000:]
                    offset = first
                    if not initial:
                        common = 0
                        for old, new in zip(previous_events, events, strict=False):
                            if old != new:
                                break
                            common += 1
                        offset = max(first, common)
                    await ws.send_json({"type": "history" if initial else "history_patch",
                                        "events": events[offset:], "offset": offset,
                                        "total": len(events), "truncated": first > 0, "nodes": nodes,
                                        "pending_choice": None})
                    previous_events = events
                next_poll = time.monotonic() + 0.75
            try:
                message = await asyncio.wait_for(ws.receive_text(), timeout=max(0.01, next_poll - time.monotonic()))
            except TimeoutError:
                continue
            if message == "ping":
                await ws.send_json({"type": "pong"})
                continue
            try:
                control = json.loads(message)
            except ValueError:
                continue
            if isinstance(control, dict) and control.get("type") == "load_history":
                before = control.get("before")
                if not isinstance(before, int) or isinstance(before, bool):
                    continue
                before = max(0, min(before, first or 0))
                offset = max(0, before - 200)
                await ws.send_json({"type": "history_page", "events": events[offset:before], "offset": offset})
                first = offset
    except WebSocketDisconnect:
        pass
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        await ws.send_json({"type": "error", "detail": "OpenCode history is temporarily unavailable"})
        await ws.close(code=4503)

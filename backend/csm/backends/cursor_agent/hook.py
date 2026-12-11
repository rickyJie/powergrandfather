"""Standalone, non-blocking Cursor hook; emits no permission overrides.

Only CSM-spawned terminal processes carry CSM_CURSOR_EVENTS_FILE. ACP and
unmanaged Cursor sessions leave this observer inactive.
"""
import fcntl
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path


def record(name, body, path):
    native = body.get("conversation_id") or body.get("session_id")
    if native != path.stem:
        return  # rotating the native chat must not poison the original owner
    data = {k: body[k] for k in ("generation_id", "status", "tool_name", "tool_use_id", "cwd") if k in body}
    roots = body.get("workspace_roots") or []
    data["cwd"] = data.get("cwd") or (roots[0] if roots else None)
    data.update(native_id=native, hook_event_name=name, ts=datetime.now(UTC).isoformat())
    path.parent.mkdir(parents=True, exist_ok=True)
    cache = path.with_suffix(".response.json")
    with path.open("a", encoding="utf-8") as output:
        fcntl.flock(output, fcntl.LOCK_EX)
        if name == "afterAgentResponse":
            cache.write_text(json.dumps({"generation_id": body.get("generation_id"),
                                         "text": str(body.get("text") or "")[:16000]}))
        elif name == "stop" and cache.exists():
            response = json.loads(cache.read_text())
            if response.get("generation_id") == body.get("generation_id"):
                data["assistant_text"] = response.get("text", "")
        output.write(json.dumps(data, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    try:
        target = os.environ.get("CSM_CURSOR_EVENTS_FILE")
        if target:
            record(sys.argv[1], json.load(sys.stdin), Path(target))
    except Exception:
        pass  # observer failures never block Cursor's own interaction
    print("{}")

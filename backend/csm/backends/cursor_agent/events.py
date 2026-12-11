from datetime import datetime

from csm.core.events import Event, EventType


def derive_events(data):
    name = data.get("hook_event_name")
    payload = {"agent": "cursor-agent", "native_store": True,
               "hook_event_name": name, "turn_id": data.get("generation_id")}
    if name == "sessionStart":
        kind = EventType.SESSION_STARTED
        payload["idle"] = True
    elif name == "beforeSubmitPrompt":
        kind = EventType.MESSAGE_USER_SENT
    elif name == "preToolUse":
        kind = EventType.SESSION_TOOL_PROGRESS
        payload.update(tool_name=data.get("tool_name"), call_id=data.get("tool_use_id"))
    elif name in {"postToolUse", "postToolUseFailure"}:
        kind = EventType.SESSION_TOOL_PROGRESS
    elif name == "stop":
        kind = EventType.MESSAGE_ASSISTANT_DONE
        payload.update(assistant_text=data.get("assistant_text", ""), aborted=data.get("status") != "completed")
    else:
        return []  # assistant text alone is not a finished tool/agent loop
    try:
        return [Event(type=kind, ts=datetime.fromisoformat(data["ts"]),
                      session_id=data["native_id"], project_path=data.get("cwd"), payload=payload)]
    except (ValueError, KeyError, TypeError):
        return []

"""Small deterministic ACP process used by transport conformance tests."""
from __future__ import annotations

import json
import os
import sys
from typing import Any


def send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


pending_prompt_id: int | None = None
pending_startup_id: int | None = None
pending_startup_load = False

for raw in sys.stdin:
    message = json.loads(raw)
    method = message.get("method")
    request_id = message.get("id")

    if method in {"session/new", "session/load"} and not os.path.isabs(
        message.get("params", {}).get("cwd", "")
    ):
        send({
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32602, "message": "cwd must be absolute"},
        })
        continue

    if method == "initialize":
        if os.getenv("FAKE_ACP_REQUIRE_FORM") == "1" and message.get(
            "params", {}
        ).get("clientCapabilities", {}).get("elicitation", {}).get("form") != {}:
            send({
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "form capability missing"},
            })
            continue
        send({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": int(os.getenv("FAKE_ACP_PROTOCOL_VERSION", "1")),
                "agentCapabilities": {
                    "loadSession": os.getenv("FAKE_ACP_LOAD_SESSION", "1") == "1"
                },
            },
        })
    elif method == "session/new":
        if os.getenv("FAKE_ACP_STARTUP_PERMISSION") == "1":
            pending_startup_id = request_id
            send({
                "jsonrpc": "2.0",
                "id": 9002,
                "method": "session/request_permission",
                "params": {
                    "sessionId": "fake-session",
                    "options": [{"optionId": "allow-once", "kind": "allow_once"}],
                },
            })
            continue
        large_update_bytes = int(os.getenv("FAKE_ACP_LARGE_UPDATE_BYTES", "0"))
        if large_update_bytes:
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "fake-session",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "x" * large_update_bytes},
                    },
                },
            })
        for index in range(int(os.getenv("FAKE_ACP_BURST_UPDATES", "0"))):
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "fake-session",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": str(index)},
                    },
                },
            })
        if os.getenv("FAKE_ACP_STARTUP_UPDATE") == "1":
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "fake-session",
                    "update": {
                        "sessionUpdate": "available_commands_update",
                        "availableCommands": [{"name": "compact"}],
                    },
                },
            })
        send({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"sessionId": "fake-session"},
        })
        if os.getenv("FAKE_ACP_EXIT_AFTER_NEW") == "1":
            break
    elif method == "session/load":
        if os.getenv("FAKE_ACP_LOAD_INVALID_PARAMS") == "1":
            send({
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "Invalid params"},
            })
            continue
        if os.getenv("FAKE_ACP_LOAD_PERMISSION") == "1":
            pending_startup_id = request_id
            pending_startup_load = True
            send({
                "jsonrpc": "2.0",
                "id": 9002,
                "method": "session/request_permission",
                "params": {
                    "sessionId": "fake-session",
                    "options": [{"optionId": "allow-once", "kind": "allow_once"}],
                },
            })
            continue
        if message.get("params", {}).get("sessionId") == "fake-session":
            if os.getenv("FAKE_ACP_LOAD_USAGE_UPDATE") == "1":
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "fake-session",
                        "update": {"sessionUpdate": "usage_update", "used": 12, "size": 200},
                    },
                })
            if os.getenv("FAKE_ACP_LOAD_FULL_REPLAY") == "1":
                for update in (
                    {"sessionUpdate": "user_message_chunk", "text": "hi"},
                    {"sessionUpdate": "agent_message_chunk", "text": "hello world"},
                ):
                    send({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {"sessionId": "fake-session", "update": update},
                    })
            if os.getenv("FAKE_ACP_LOAD_REPLAY") == "1":
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "fake-session",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "historical reply"},
                        },
                    },
                })
            send({
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {},
            })
        else:
            send({
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32000, "message": "session not found"},
            })
    elif method == "session/prompt":
        if os.getenv("FAKE_ACP_PROMPT_ERROR") == "1":
            send({
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32000, "message": "fake prompt failed"},
            })
            continue
        pending_prompt_id = request_id
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "fake-session",
                "update": {"sessionUpdate": "agent_message_chunk", "text": "hello"},
            },
        })
        if os.getenv("FAKE_ACP_LIVE_USAGE_UPDATE") == "1":
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "fake-session",
                    "update": {"sessionUpdate": "usage_update", "used": 20, "size": 200},
                },
            })
        send({
            "jsonrpc": "2.0",
            "id": 9001,
            "method": "session/request_permission",
            "params": {
                "sessionId": "fake-session",
                "toolCall": {"title": "read file", "toolCallId": "call-1"},
                "options": [
                    {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                ],
            },
        })
        if os.getenv("FAKE_ACP_FAIL_AFTER_PERMISSION") == "1":
            send({
                "jsonrpc": "2.0",
                "id": pending_prompt_id,
                "error": {"code": -32000, "message": "fake failure after permission"},
            })
            pending_prompt_id = None
        elif os.getenv("FAKE_ACP_AUTO_CANCEL") == "1" or os.getenv(
            "FAKE_ACP_AUTO_END"
        ) == "1":
            send({
                "jsonrpc": "2.0",
                "id": pending_prompt_id,
                "result": {"stopReason": (
                    "end_turn" if os.getenv("FAKE_ACP_AUTO_END") == "1"
                    else "cancelled"
                )},
            })
            pending_prompt_id = None
    elif method == "session/cancel" and pending_prompt_id is not None:
        send({
            "jsonrpc": "2.0",
            "id": pending_prompt_id,
            "result": {"stopReason": "cancelled"},
        })
        pending_prompt_id = None
    elif request_id == 9001 and "result" in message and pending_prompt_id is not None:
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "fake-session",
                "update": {"sessionUpdate": "agent_message_chunk", "text": " world"},
            },
        })
        result: dict[str, Any] = {"stopReason": "end_turn"}
        if os.getenv("FAKE_ACP_TURN_USAGE") == "1":
            result["usage"] = {
                "totalTokens": 15,
                "inputTokens": 10,
                "outputTokens": 5,
                "thoughtTokens": 2,
            }
        send({
            "jsonrpc": "2.0",
            "id": pending_prompt_id,
            "result": result,
        })
        pending_prompt_id = None
    elif request_id == 9002 and "result" in message and pending_startup_id is not None:
        send({
            "jsonrpc": "2.0",
            "id": pending_startup_id,
            "result": {} if pending_startup_load else {"sessionId": "fake-session"},
        })
        pending_startup_id = None
        pending_startup_load = False
    elif request_id is not None and "method" in message:
        send({
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": "method not found"},
        })

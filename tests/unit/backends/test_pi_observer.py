import json
import os
import subprocess
from pathlib import Path


def test_actual_extension_waits_for_agent_end_and_tracks_session_switch(tmp_path):
    observer = Path(__file__).parents[3] / "backend/csm/backends/pi/observer.mjs"
    output = tmp_path / "events.jsonl"
    script = """
const { default: observer } = await import(process.argv[1]);
const handlers = {};
const ctx = { cwd: '/repo', isIdle: () => true,
  sessionManager: { getSessionId: () => native, getSessionFile: () => '/repo/history.jsonl' } };
let native = '11111111-1111-4111-8111-111111111111';
observer({ on: (name, fn) => { handlers[name] = fn } });
handlers.session_start({}, ctx);
handlers.agent_start({}, ctx);
handlers.tool_execution_start({ toolName: 'bash', toolCallId: 'b' }, ctx);
handlers.tool_execution_start({ toolName: 'read', toolCallId: 'r' }, ctx);
handlers.tool_execution_end({ toolCallId: 'r' }, ctx);
handlers.tool_execution_end({ toolCallId: 'b' }, ctx);
handlers.agent_end({ messages: [
  { role: 'assistant', stopReason: 'toolUse', content: [] },
  { role: 'toolResult', content: [] },
  { role: 'assistant', stopReason: 'stop', content: [{ type: 'text', text: 'done' }] }
] }, ctx);
native = '22222222-2222-4222-8222-222222222222';
handlers.session_start({}, ctx);
"""
    subprocess.run(["node", "--input-type=module", "-e", script, observer.as_uri()],
                   env={**os.environ, "CSM_PI_EVENTS_FILE": str(output), "CSM_PI_SESSION_ID": "managed"},
                   check=True, capture_output=True, text=True, timeout=10)
    rows = [json.loads(line) for line in output.read_text().splitlines()]
    assert [r["event"] for r in rows] == ["session_start", "agent_start", "tool", "tool", "tool", "tool", "agent_end", "session_start"]
    assert [r["tool"] for r in rows[2:6]] == ["bash", "read", "bash", None]
    assert rows[6]["assistant_text"] == "done"
    assert not rows[6]["aborted"]
    assert rows[1]["turn_id"] == rows[6]["turn_id"]
    assert rows[0]["native"] != rows[-1]["native"]
    assert rows[-1]["status"] == "idle"

"""A subagent is reachable over the session's own chat socket.

It is not a Session row and deliberately never becomes one: it has no pid,
cannot be sent to and cannot be resumed, so giving it a row would mean teaching
every lifecycle hook that some sessions have no process behind them. Instead
`?subagent=<agentId>` swaps the transcript the same handler tails, which is why
history paging, the jump rail and the tail all work on it unchanged.

The other half of the feature is the reverse direction: a subagent writes
NOTHING into the transcript that launched it, and its tool_result is filed the
instant it is launched, so from the parent side a 40-minute agent is a card
that reported success and then went silent. `subagent_progress` frames are what
fill that gap.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import csm.api.sessions as sessions_mod
from csm.api.sessions import router as sessions_router
from csm.models.session import SessionStatus
from fastapi import FastAPI
from fastapi.testclient import TestClient

AID = "a641ddee16d71a9f0"


class _Mgr:
    def __init__(self, row):
        self._row = row

    async def get_session(self, sid):  # noqa: ANN001 - test double
        return self._row


def _row(tmp_path, pending_choice=None):
    return SimpleNamespace(
        status=SessionStatus.RUNNING,
        agent="claude",
        external_session_id="12121212-3434-5656-7878-909090909090",
        cwd=str(tmp_path),
        pending_choice=pending_choice,
    )


def _app(row) -> FastAPI:
    app = FastAPI()
    app.include_router(sessions_router)
    app.state.session_manager = _Mgr(row)
    return app


def _assistant(text, stop_reason=None):
    msg = {"role": "assistant", "content": [{"type": "text", "text": text}]}
    if stop_reason:
        msg["stop_reason"] = stop_reason
    return {"type": "assistant", "timestamp": "2026-09-08T07:39:34Z", "message": msg}


def _tool_use(tid, name, **inp):
    return {"type": "assistant", "timestamp": "2026-09-08T07:39:35Z", "message": {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def _setup(tmp_path, monkeypatch, parent_records, subagent_records=None,
           agent_id=AID):
    """Lay out `<tmp>/conv.jsonl` + `<tmp>/conv/subagents/agent-<id>.jsonl`,
    which is exactly how claude lays them out relative to each other."""
    jsonl = tmp_path / "conv.jsonl"
    jsonl.write_text("".join(json.dumps(r) + "\n" for r in parent_records))
    if subagent_records is not None:
        d = tmp_path / "conv" / "subagents"
        d.mkdir(parents=True)
        (d / f"agent-{agent_id}.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in subagent_records)
        )
    monkeypatch.setattr(
        sessions_mod, "conversation_jsonl_path", lambda *a, **k: jsonl
    )
    return jsonl


def _drain_for(ws, kind, limit=12):
    for _ in range(limit):
        frame = ws.receive_json()
        if frame.get("type") == kind:
            return frame
    raise AssertionError(f"never saw a {kind!r} frame")


# ── entering a subagent ────────────────────────────────────────────────────

def test_agent_param_streams_the_subagent_transcript(tmp_path, monkeypatch):
    _setup(
        tmp_path, monkeypatch,
        parent_records=[_assistant("我起一个 agent 去查。")],
        subagent_records=[
            _assistant("先看目录结构。"),
            _assistant("查完了，三个问题。", stop_reason="end_turn"),
        ],
    )
    app = _app(_row(tmp_path))

    with TestClient(app) as client:
        with client.websocket_connect(
            f"/api/sessions/s1/messages?subagent={AID}"
        ) as ws:
            history = _drain_for(ws, "history")

    texts = [e["text"] for e in history["events"] if e["type"] == "assistant_text"]
    assert texts == ["先看目录结构。", "查完了，三个问题。"]
    assert "我起一个 agent 去查。" not in texts, "parent transcript leaked in"


def test_without_the_param_the_parent_transcript_is_streamed(tmp_path, monkeypatch):
    """The same socket, unchanged, for every existing client."""
    _setup(
        tmp_path, monkeypatch,
        parent_records=[_assistant("我起一个 agent 去查。")],
        subagent_records=[_assistant("先看目录结构。")],
    )
    app = _app(_row(tmp_path))

    with TestClient(app) as client:
        with client.websocket_connect("/api/sessions/s1/messages") as ws:
            history = _drain_for(ws, "history")

    texts = [e["text"] for e in history["events"] if e["type"] == "assistant_text"]
    assert texts == ["我起一个 agent 去查。"]


def test_an_unknown_agent_id_closes_permanently(tmp_path, monkeypatch):
    """4404, not the retryable 4503 the not-ready path uses: all 328 launches
    in the local corpus have their file on disk from the moment they are
    announced, so a missing one is a wrong id and retrying cannot help."""
    _setup(tmp_path, monkeypatch, parent_records=[_assistant("hi")])
    app = _app(_row(tmp_path))

    with TestClient(app) as client:
        with client.websocket_connect(
            "/api/sessions/s1/messages?subagent=aDoesNotExist"
        ) as ws:
            assert ws.receive_json()["type"] == "error"


def test_a_traversing_agent_id_is_refused(tmp_path, monkeypatch):
    """The id is interpolated into a filesystem path. Loopback-only is not a
    reason to resolve `../../`."""
    _setup(tmp_path, monkeypatch, parent_records=[_assistant("hi")])
    app = _app(_row(tmp_path))

    with TestClient(app) as client:
        with client.websocket_connect(
            "/api/sessions/s1/messages?subagent=../../../etc/passwd"
        ) as ws:
            frame = ws.receive_json()

    assert frame["type"] == "error"
    assert frame["detail"] == "bad agent id"


def test_a_picker_does_not_follow_the_user_into_a_subagent(tmp_path, monkeypatch):
    """`pending_choice` belongs to the session. Rendering it on a screen with
    no way to answer it leaves a panel nobody can dismiss."""
    choice = {"tool_id": "toolu_x", "questions": [{"question": "which?"}]}
    _setup(
        tmp_path, monkeypatch,
        parent_records=[_assistant("hi")],
        subagent_records=[_assistant("sub")],
    )
    app = _app(_row(tmp_path, pending_choice=choice))

    with TestClient(app) as client:
        with client.websocket_connect("/api/sessions/s1/messages") as ws:
            assert _drain_for(ws, "session_status")["pending_choice"] == choice
        with client.websocket_connect(
            f"/api/sessions/s1/messages?subagent={AID}"
        ) as ws:
            assert _drain_for(ws, "session_status")["pending_choice"] is None


# ── progress from the parent view ──────────────────────────────────────────

def test_the_parent_view_reports_what_a_subagent_is_doing(tmp_path, monkeypatch):
    """The card's own result says nothing after launch, so this frame is the
    only thing that can distinguish "working" from "finished"."""
    _setup(
        tmp_path, monkeypatch,
        parent_records=[_assistant("我起一个 agent 去查。")],
        subagent_records=[
            _assistant("先查一下。"),
            _tool_use("t1", "Grep", pattern="isSidechain"),
        ],
    )
    app = _app(_row(tmp_path))

    with TestClient(app) as client:
        with client.websocket_connect("/api/sessions/s1/messages") as ws:
            frame = _drain_for(ws, "subagent_progress")

    state = frame["agents"][AID]
    assert state["status"] == "running"
    assert state["tool"] == "Grep"
    assert state["tool_arg"] == "isSidechain"


def test_a_finished_subagent_reports_ended(tmp_path, monkeypatch):
    _setup(
        tmp_path, monkeypatch,
        parent_records=[_assistant("hi")],
        subagent_records=[_assistant("报告：三个问题。", stop_reason="end_turn")],
    )
    app = _app(_row(tmp_path))

    with TestClient(app) as client:
        with client.websocket_connect("/api/sessions/s1/messages") as ws:
            frame = _drain_for(ws, "subagent_progress")

    assert frame["agents"][AID]["status"] == "ended"


def test_a_session_with_no_subagents_sends_no_progress(tmp_path, monkeypatch):
    """Most sessions never launch one, and a frame every 2s down the tunnel
    for nothing is exactly the traffic this poller must not generate."""
    _setup(tmp_path, monkeypatch, parent_records=[_assistant("hi")])
    app = _app(_row(tmp_path))

    with TestClient(app) as client:
        with client.websocket_connect("/api/sessions/s1/messages") as ws:
            _drain_for(ws, "history")
            # Drain to the pong rather than reading a fixed number of frames:
            # the frame under test is one that must never arrive, so counting
            # reads is a test that hangs forever when it passes.
            ws.send_text("ping")
            seen = []
            for _ in range(8):
                seen.append(ws.receive_json().get("type"))
                if seen[-1] == "pong":
                    break

    assert seen[-1] == "pong", seen
    assert "subagent_progress" not in seen

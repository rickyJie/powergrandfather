"""Codex version fixtures through real projection, history and live routing."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from csm.adapters.jsonl_tail import CodexRawRecord
from csm.api.sessions import _SessionMessageBody, send_session_message
from csm.core.codex_events import derive_codex_events
from csm.core.event_stream import EventStream
from csm.core.events import EventType
from csm.models import Base, FileState, Session, WorkInterval
from csm.models.session import SessionStatus, SessionType
from csm.modules.agent.jsonl_fast_tail import JsonlFastTail, get_history
from csm.modules.agent.message_router import TranscriptRouter, route_record
from csm.modules.session_manager.manager import SessionManager
from csm.modules.worktime.tracker import WorktimeTracker
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


def record(kind, payload):
    return {"type": kind, "timestamp": "2026-09-26T08:00:00Z", "payload": payload}


def message(role, text, phase=None, turn="t1", mid="m1", kinds=None):
    return record("response_item", {
        "type": "message", "role": role, "id": mid, "phase": phase,
        "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
        "internal_chat_message_metadata_passthrough": {
            "turn_id": turn, "content_item_kinds": kinds or ["user.text" if role == "user" else "assistant.text"],
        },
    })


def call(name, cid, **args):
    return record("response_item", {"type": "function_call", "name": name,
                                    "call_id": cid, "arguments": json.dumps(args)})


def result(cid, output):
    return record("response_item", {"type": "function_call_output", "call_id": cid, "output": output})


@pytest.fixture
async def projection(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    async with sm() as db:
        db.add(Session(id="s", cwd="/compat", type=SessionType.INTERACTIVE,
                       status=SessionStatus.IDLE, agent="codex", external_session_id="thread"))
        await db.commit()
    es = EventStream(projects_root=tmp_path, sessionmaker=sm, seed_stale_history_as_idle=False)
    yield es, sm
    await engine.dispose()


async def project(es, *records):
    events = [ev for i, obj in enumerate(records)
              for ev in derive_codex_events(CodexRawRecord(
                  "/compat/rollout.jsonl", "thread", "/compat", "gpt-6", i, i * 100, obj))]
    await es._project_adapter_events(events, "codex")


async def session(sm):
    async with sm() as db:
        return await db.get(Session, "s")


async def test_new_turn_and_late_old_completion(projection):
    es, sm = projection
    await project(es, record("event_msg", {"type": "task_started", "turn_id": "old"}),
                  record("event_msg", {"type": "task_complete", "turn_id": "old"}),
                  record("event_msg", {"type": "task_started", "turn_id": "new"}),
                  message("user", "continue", turn="new"))
    assert (await session(sm)).status == SessionStatus.RUNNING
    await project(es, record("event_msg", {"type": "task_complete", "turn_id": "old"}))
    assert (await session(sm)).status == SessionStatus.RUNNING
    await project(es, record("event_msg", {"type": "task_complete", "turn_id": "new"}),
                  record("event_msg", {"type": "user_message", "message": "late echo"}))
    assert (await session(sm)).status == SessionStatus.IDLE


async def test_parallel_tools_clear_only_matching_call(projection):
    es, sm = projection
    await project(es, call("exec_command", "a", cmd="first"), call("exec_command", "b", cmd="second"))
    await project(es, result("a", "returned"))
    assert (await session(sm)).current_tool == "Bash: second"
    await project(es, result("b", "returned"))
    row = await session(sm)
    assert row.current_tool is None
    assert row.status == SessionStatus.RUNNING


async def test_async_receipt_retains_question_and_queued_blocking(projection):
    es, sm = projection
    questions = [{"question": "Choose", "options": [{"label": "A"}]}]
    await project(es, call("request_user_input_async", "async", questions=questions),
                  result("async", [{"type": "text", "text": '{"accepted":true}'}]))
    row = await session(sm)
    assert row.status == SessionStatus.RUNNING
    assert row.pending_choice["tool_id"] == "async"
    await project(es, call("request_user_input", "blocking", questions=questions),
                  call("exec_command", "shell", cmd="still working"))
    assert (await session(sm)).status == SessionStatus.WAITING_INPUT
    await project(es, result("blocking", {"answers": {"q": ["A"]}}))
    row = await session(sm)
    assert row.status == SessionStatus.RUNNING
    assert row.pending_choice["tool_id"] == "async"
    await project(es, result("async", {"answers": {"q": ["A"]}}))
    assert (await session(sm)).pending_choice is None


async def test_native_nonblocking_request(projection):
    es, sm = projection
    await project(es, record("event_msg", {"type": "request_user_input", "call_id": "q",
                  "turn_id": "t1", "isBlocking": False, "questions": [{"question": "Answer"}]}))
    row = await session(sm)
    assert row.status == SessionStatus.RUNNING
    assert row.pending_choice["isBlocking"] is False
    await project(es, record("event_msg", {"type": "turn_aborted", "turn_id": "t1"}))
    assert (await session(sm)).pending_choice is None


async def test_next_turn_text_clears_only_previous_async_prompt(projection):
    es, sm = projection
    questions = [{"title": "Which repository?", "options": ["A", "B"]}]
    await project(es, record("event_msg", {"type": "task_started", "turn_id": "ask"}),
                  call("request_user_input_async", "q", questions=questions),
                  result("q", '{"accepted":true}'),
                  message("user", "Same-turn steering", turn="ask"),
                  record("event_msg", {"type": "task_complete", "turn_id": "ask"}))
    assert (await session(sm)).pending_choice["tool_id"] == "q"

    await project(es, record("event_msg", {"type": "task_started", "turn_id": "reply"}),
                  message("user", "Use the second repository", turn="reply", mid="answer"),
                  call("request_user_input", "blocking", questions=questions))
    row = await session(sm)
    assert row.pending_choice["tool_id"] == "blocking"
    assert row.pending_choice["queued"] == []
    assert row.status == SessionStatus.WAITING_INPUT


async def test_startup_recovers_already_answered_legacy_choice(projection, tmp_path):
    es, sm = projection
    path = tmp_path / "rollout.jsonl"
    questions = [{"title": "Which repository?", "options": ["A", "B"]}]
    records = [
        record("event_msg", {"type": "task_started", "turn_id": "ask"}),
        call("request_user_input_async", "answered", questions=questions),
        result("answered", '{"accepted":true}'),
        record("event_msg", {"type": "task_complete", "turn_id": "ask"}),
        record("event_msg", {"type": "task_started", "turn_id": "reply"}),
        message("user", "Use the second repository", turn="reply"),
        call("request_user_input_async", "open", questions=questions),
    ]
    consumed = "".join(json.dumps(r) + "\n" for r in records)
    unconsumed = record("event_msg", {"type": "task_started", "turn_id": "later"})
    path.write_text(consumed + json.dumps(unconsumed) + "\n")

    async with sm() as db:
        row = await db.get(Session, "s")
        row.rollout_path = str(path)
        choice = {"tool": "request_user_input_async", "isBlocking": False,
                  "input": {"questions": questions}}
        row.pending_choice = {**choice, "tool_id": "answered", "step": 0,
                              "queued": [{**choice, "tool_id": "open", "step": 0}]}
        db.add(FileState(agent="codex", artifact_path=str(path), last_offset=len(consumed.encode()),
                         last_mtime=path.stat().st_mtime, session_id="thread"))
        await db.commit()

    await es.start()
    try:
        row = await session(sm)
        assert row.pending_choice["tool_id"] == "open"
        assert row.pending_choice["from_previous_turn"] is False
        assert row.pending_choice["queued"] == []
        assert row.status == SessionStatus.IDLE
    finally:
        await es.stop()


async def test_explicit_host_reply_resolves_only_identified_request(projection):
    es, sm = projection
    questions = [{"title": "First", "options": ["A", "B"]}]
    await project(es, call("request_user_input_async", "q1", questions=questions),
                  call("request_user_input_async", "q2", questions=questions))
    await project(es, message("user", "unrelated steering message"))
    assert (await session(sm)).pending_choice["tool_id"] == "q1"
    reply = "<send_user_message_question_reply>" + json.dumps([
        {"answer": "A", "questionItemId": json.dumps(["request_user_input_async", "q1", 0])}
    ]) + "</send_user_message_question_reply>"
    await project(es, record("event_msg", {"type": "task_started", "turn_id": "reply"}),
                  message("user", reply, turn="reply", mid="reply"))
    assert (await session(sm)).pending_choice["tool_id"] == "q2"
    assert route_record(message("user", reply, mid="reply"))[0]["text"] == "A"


async def test_mobile_answer_cursor_idempotency_and_stale_request(projection):
    es, sm = projection
    await project(es, call("request_user_input", "q", questions=[
        {"question": "First", "options": [{"label": "A"}]},
        {"question": "Second", "options": [{"label": "B"}]},
    ]))

    async def get(_sid):
        return await session(sm)

    mgr = SimpleNamespace(get_session=get, write_input_sequence=AsyncMock(return_value=(1, 1)))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(session_manager=mgr, sessionmaker=sm)))
    body = _SessionMessageBody(text="1", raw=True, choice_tool_id="q", choice_step=0, client_msg_id=str(uuid4()))
    sent = await send_session_message("s", body, request)
    assert sent["pending_choice"]["step"] == 1
    retry = await send_session_message("s", body, request)
    assert retry["deduped"] is True
    assert mgr.write_input_sequence.await_count == 1
    assert mgr.write_input_sequence.await_args.args[1] == [b"1"]
    with pytest.raises(HTTPException) as exc:
        await send_session_message("s", body.model_copy(update={"client_msg_id": str(uuid4())}), request)
    assert exc.value.status_code == 409
    final = body.model_copy(update={"choice_step": 1, "client_msg_id": str(uuid4())})
    assert (await send_session_message("s", final, request))["pending_choice"] is None
    assert (await session(sm)).status == SessionStatus.RUNNING


async def test_failed_mobile_answer_does_not_advance(projection):
    es, sm = projection
    await project(es, call("request_user_input", "q", questions=[{"options": [{"label": "A"}]}]))

    async def get(_sid):
        return await session(sm)

    mgr = SimpleNamespace(get_session=get, write_input_sequence=AsyncMock(return_value=(0, 1)))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(session_manager=mgr, sessionmaker=sm)))
    body = _SessionMessageBody(text="1", raw=True, choice_tool_id="q", choice_step=0, client_msg_id=str(uuid4()))
    with pytest.raises(HTTPException) as exc:
        await send_session_message("s", body, request)
    assert exc.value.status_code == 409
    assert (await session(sm)).pending_choice["step"] == 0


async def test_worktime_uses_turn_start_and_ignores_late_echo(projection):
    es, sm = projection
    tracker = WorktimeTracker(sm, es)
    rows = [record("event_msg", {"type": "task_started", "turn_id": "t1"}),
            message("user", "hello"),
            record("event_msg", {"type": "task_complete", "turn_id": "t1"}),
            record("event_msg", {"type": "user_message", "message": "late echo"})]
    for i, row in enumerate(rows):
        for event in derive_codex_events(CodexRawRecord("/rollout", "thread", "/compat", None, i, i * 100, row)):
            await tracker._on_event(event)
    async with sm() as db:
        intervals = list((await db.execute(select(WorkInterval))).scalars())
        assert len(intervals) == 1
        assert intervals[0].end_ts is not None


async def test_codex_interrupt_waits_for_acknowledgement(projection):
    es, sm = projection
    await project(es, record("event_msg", {"type": "task_started", "turn_id": "t1"}))
    mgr = object.__new__(SessionManager)
    mgr._sm, mgr._es = sm, es
    await mgr._on_interrupt("s")
    assert (await session(sm)).status == SessionStatus.RUNNING
    await project(es, record("event_msg", {"type": "turn_aborted", "turn_id": "t1"}))
    assert (await session(sm)).status == SessionStatus.IDLE


async def test_ambiguous_cwd_waits_for_exact_binding(projection):
    es, sm = projection
    tracker = WorktimeTracker(sm, es)
    es.subscribe([EventType.SESSION_TURN_STARTED], tracker._on_event)
    async with sm() as db:
        first = await db.get(Session, "s")
        first.external_session_id = None
        db.add(Session(id="other", cwd="/compat", type=SessionType.INTERACTIVE,
                       status=SessionStatus.IDLE, agent="codex"))
        await db.commit()
    await project(es, record("event_msg", {"type": "task_started", "turn_id": "t1"}))
    assert es.replay() == []
    async with sm() as db:
        assert (await db.get(Session, "s")).external_session_id is None
        assert (await db.get(Session, "other")).external_session_id is None
        row = await db.get(Session, "s")
        row.external_session_id = "thread"
        await db.commit()
    await es._project_adapter_events([], "codex")
    assert (await session(sm)).status == SessionStatus.RUNNING
    notifications = es.replay()
    assert len(notifications) == 1
    assert notifications[0].payload["session_state"]["status"] == "running"
    async with sm() as db:
        assert (await db.get(Session, "other")).status == SessionStatus.IDLE
        intervals = list((await db.execute(select(WorkInterval))).scalars())
        assert len(intervals) == 1
        assert intervals[0].session_id == "s"


def test_visible_messages_and_dual_write_dedup():
    router = TranscriptRouter()
    rows = [record("event_msg", {"type": "task_started", "turn_id": "t1"}),
            message("user", "hello"),
            record("event_msg", {"type": "user_message", "message": "hello"}),
            message("assistant", "checking", "commentary", mid="m2"),
            record("event_msg", {"type": "item_completed", "turn_id": "t1", "item": {
                "type": "AgentMessage", "id": "m2", "phase": "commentary",
                "content": [{"type": "Text", "text": "checking"}]}}),
            message("assistant", "finished", "final_answer", mid="m3"),
            record("event_msg", {"type": "task_complete", "last_agent_message": "finished", "turn_id": "t1"})]
    events = [event for row in rows for event in router.route(row)]
    assert [e["text"] for e in events] == ["hello", "checking", "finished"]
    assert router.route(message("user", "injected", kinds=["agents_md.instructions"])) == []
    assert router.route(record("response_item", {"type": "agent_message", "content": "team only"})) == []
    router.route(record("event_msg", {"type": "task_started", "turn_id": "t2"}))
    assert router.route(message("user", "hello", turn="t2", mid="m4"))[0]["text"] == "hello"


@pytest.mark.parametrize("text", [
    "<recommended_plugins>\nplugin catalogue\n</recommended_plugins>",
    "# AGENTS.md instructions for /workspace\n\n<INSTRUCTIONS>\nrules\n</INSTRUCTIONS>",
    "<environment_context>\n  <cwd>/workspace</cwd>\n</environment_context>",
    "<codex_internal_context source=\"goal\">\nstate\n</codex_internal_context>",
    "<turn_aborted>\nThe user interrupted the previous turn.\n</turn_aborted>",
])
def test_legacy_injected_user_messages_without_kinds_are_hidden(text):
    row = record("response_item", {
        "type": "message", "role": "user", "id": "legacy-injected",
        "content": [{"type": "input_text", "text": text}],
        "internal_chat_message_metadata_passthrough": {"turn_id": "legacy-turn"},
    })

    assert route_record(row) == []
    raw = CodexRawRecord("/rollout", "thread", "/compat", None, 0, 0, row)
    assert list(derive_codex_events(raw)) == []


def test_legacy_user_message_without_kinds_remains_visible():
    row = record("response_item", {
        "type": "message", "role": "user", "id": "legacy-user",
        "content": [{"type": "input_text", "text": "帮我调研下 Codex CLI 最新用法"}],
        "internal_chat_message_metadata_passthrough": {"turn_id": "legacy-turn"},
    })

    assert route_record(row)[0]["text"] == "帮我调研下 Codex CLI 最新用法"


def test_dual_write_dedup_before_task_started_uses_response_turn():
    router = TranscriptRouter()
    rows = [
        message("user", "hello", turn="early-turn"),
        record("event_msg", {"type": "user_message", "message": "hello"}),
        message("assistant", "finished", "final_answer", turn="early-turn", mid="m2"),
        record("event_msg", {"type": "task_complete", "last_agent_message": "finished"}),
    ]

    events = [event for row in rows for event in router.route(row)]
    assert [event["text"] for event in events] == ["hello", "finished"]


async def test_history_to_tail_dedup_and_independent_sessions(tmp_path):
    path = tmp_path / "rollout.jsonl"
    rows = [record("event_msg", {"type": "task_started", "turn_id": "t1"}),
            message("assistant", "finished", "final_answer")]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    history, offset = await get_history(path)
    events = []

    async def receive(e):
        events.append(e)

    tail = JsonlFastTail(path=path, on_event=receive)
    await tail.start(replay_from_start=False, start_offset=offset)
    await tail.stop()
    try:
        with path.open("a") as f:
            f.write(json.dumps(record("event_msg", {"type": "task_complete", "last_agent_message": "finished"})) + "\n")
        await tail._scan_once()
        assert [e["text"] for e in history] == ["finished"]
        assert events == []
        other = tmp_path / "other.jsonl"
        other.write_text(path.read_text())
        other_history, _ = await get_history(other)
        assert [e["text"] for e in other_history] == ["finished"]
    finally:
        await tail.stop()


@pytest.mark.parametrize("output,expected", [
    ({"exit_code": 1}, False), ({"exit_code": 0}, True),
    ([{"type": "text", "text": "Process exited with code 1\nfailed"}], False),
    ({"accepted": True}, None), ("returned without execution status", None),
])
def test_result_outcome_is_explicit(output, expected):
    event = route_record(result("tool", output))[0]
    assert event["ok"] is expected
    if output == {"accepted": True}:
        assert event["pending_resolved"] is False

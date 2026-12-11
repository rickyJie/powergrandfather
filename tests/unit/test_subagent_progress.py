"""Liveness rules for a running subagent.

Record shapes here are copied from real `subagents/agent-*.jsonl` files. The
cases that matter are the ones where a plausible simpler rule gets it wrong —
each of those carries the corpus measurement that ruled the simpler rule out.
"""
from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from csm.modules.agent import subagent_progress
from csm.modules.agent.subagent_progress import (
    _QUIET_DONE_SEC,
    SubagentProber,
    agent_id_from_filename,
    subagent_transcript,
    subagents_dir,
)

AID = "a641ddee16d71a9f0"

# Captured before any test can monkeypatch `time.time` out from under it.
real_time = time.time


def _iso(delta_sec: float = 0.0) -> str:
    return (
        (datetime.now(UTC) + timedelta(seconds=delta_sec))
        .isoformat()
        .replace("+00:00", "Z")
    )


# A record written just now. Freshness is part of the fixture, not decoration:
# a finished-LOOKING tail is only believed after `_QUIET_DONE_SEC`, so a test
# about tail SHAPE has to describe an agent that is plausibly still at work.
_NOW = _iso()


def _assistant(*blocks, stop_reason=None, ts=_NOW):
    msg = {"role": "assistant", "content": list(blocks)}
    if stop_reason is not None:
        msg["stop_reason"] = stop_reason
    return {"type": "assistant", "timestamp": ts, "isSidechain": True,
            "agentId": AID, "message": msg}


def _user_result(tool_use_id, text="ok", ts=_NOW):
    return {"type": "user", "timestamp": ts, "isSidechain": True, "agentId": AID,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_use_id, "content": text}]}}


def _text(t):
    return {"type": "text", "text": t}


def _tool(tid, name, **inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def _write(directory: Path, records, agent_id=AID) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    p = directory / f"agent-{agent_id}.jsonl"
    with open(p, "w") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")
    return p


def _append(path: Path, records):
    with open(path, "a") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")


# ── path derivation ────────────────────────────────────────────────────────

def test_subagents_dir_hangs_off_the_resolved_transcript():
    """Derived from the resolved path, never recomputed from cwd — the project
    directory encoding is not deterministic (`sample_pipeline` becomes
    `sample-pipeline` while `MyPipeline_auto` does not)."""
    main = Path("/home/u/.claude/projects/-data-x/3020121b.jsonl")

    assert subagents_dir(main) == Path(
        "/home/u/.claude/projects/-data-x/3020121b/subagents")
    assert subagent_transcript(main, AID).name == f"agent-{AID}.jsonl"


def test_only_agent_files_are_read():
    assert agent_id_from_filename(f"agent-{AID}.jsonl") == AID
    assert agent_id_from_filename("notes.jsonl") is None
    assert agent_id_from_filename("agent-.jsonl") is None


# ── the liveness rule ──────────────────────────────────────────────────────

def test_an_unanswered_tool_use_is_what_it_is_doing_now(tmp_path):
    d = tmp_path / "subagents"
    _write(d, [
        _assistant(_text("先看目录结构。")),
        _assistant(_tool("t1", "Grep", pattern="isSidechain")),
    ])
    state = SubagentProber(d).scan()[AID]

    assert state["status"] == "running"
    assert state["tool"] == "Grep"
    assert state["tool_arg"] == "isSidechain"


def test_an_answered_tool_use_stops_being_current(tmp_path):
    d = tmp_path / "subagents"
    _write(d, [
        _assistant(_tool("t1", "Grep", pattern="isSidechain")),
        _user_result("t1"),
        _assistant(_tool("t2", "Read", file_path="/data/x.py")),
    ])
    state = SubagentProber(d).scan()[AID]

    assert state["tool"] == "Read"
    assert state["tool_arg"] == "/data/x.py"


def test_a_finished_agent_is_ended(tmp_path):
    """All 327 real endings look like this: assistant, text, no tool_use, no
    unanswered call, terminal stop_reason."""
    d = tmp_path / "subagents"
    _write(d, [
        _assistant(_tool("t1", "Grep", pattern="x")),
        _user_result("t1"),
        _assistant(_text("分析完成。三个问题：…"), stop_reason="end_turn"),
    ])
    state = SubagentProber(d).scan()[AID]

    assert state["status"] == "ended"
    assert state["last_text"].startswith("分析完成")


def test_stop_sequence_is_also_an_ending(tmp_path):
    """26 of 327 real endings. Dropping it would leave them spinning forever."""
    d = tmp_path / "subagents"
    _write(d, [_assistant(_text("done"), stop_reason="stop_sequence")])

    assert SubagentProber(d).scan()[AID]["status"] == "ended"


def test_mid_turn_prose_is_not_an_ending(tmp_path):
    """THE case the whole rule exists for. An agent that has written a
    paragraph and not yet called its next tool is structurally identical to one
    that has written its final report — 2211 such windows in the corpus, and
    2122 of them carry no stop_reason. Waiting them out is not an option
    either: p90 11.5s, p99 236s."""
    d = tmp_path / "subagents"
    _write(d, [
        _assistant(_tool("t1", "Bash", command="ls")),
        _user_result("t1"),
        _assistant(_text("目录里有三个模块，我逐个看。")),  # no stop_reason
    ])

    assert SubagentProber(d).scan()[AID]["status"] == "running"


def test_a_tool_use_stop_reason_is_not_an_ending(tmp_path):
    """84 of the 2211 mid-run windows. The model stopped to call something."""
    d = tmp_path / "subagents"
    _write(d, [_assistant(_text("接下来查一下"), stop_reason="tool_use")])

    assert SubagentProber(d).scan()[AID]["status"] == "running"


def test_text_alongside_an_unanswered_call_is_not_an_ending(tmp_path):
    """Without the pending check a mid-run tail reads as finished half the
    time — 166 of 327 random cut points."""
    d = tmp_path / "subagents"
    _write(d, [
        _assistant(_text("我查一下"), _tool("t9", "Grep", pattern="x")),
        _assistant(_text("还在想"), stop_reason="end_turn"),
    ])

    assert SubagentProber(d).scan()[AID]["status"] == "running"


def test_an_attachment_record_moves_the_clock_but_not_the_verdict(tmp_path):
    """`attachment` records carry no message. They must not reset a verdict the
    previous record established, but they are still activity."""
    d = tmp_path / "subagents"
    _write(d, [
        _assistant(_text("done"), stop_reason="end_turn", ts="2026-09-08T07:00:00Z"),
        {"type": "attachment", "timestamp": "2026-09-08T07:05:00Z",
         "agentId": AID, "attachment": {"type": "deferred_tools_delta"}},
    ])
    state = SubagentProber(d).scan()[AID]

    assert state["status"] == "ended"
    assert state["updated"] == "2026-09-08T07:05:00Z"


# ── incremental reading ────────────────────────────────────────────────────

def test_an_unchanged_directory_reports_nothing(tmp_path):
    """An idle session must not push a frame every tick down the tunnel."""
    d = tmp_path / "subagents"
    _write(d, [_assistant(_tool("t1", "Grep", pattern="x"))])
    prober = SubagentProber(d)

    assert prober.scan() is not None
    assert prober.scan() is None


def test_no_subagents_directory_is_not_an_error(tmp_path):
    """Most sessions never launch one."""
    assert SubagentProber(tmp_path / "nope").scan() is None


def test_growth_is_read_incrementally_and_flips_the_verdict(tmp_path):
    d = tmp_path / "subagents"
    p = _write(d, [_assistant(_tool("t1", "Grep", pattern="x"))])
    prober = SubagentProber(d)
    assert prober.scan()[AID]["status"] == "running"

    _append(p, [_user_result("t1"),
                _assistant(_text("好了"), stop_reason="end_turn")])
    state = prober.scan()[AID]

    assert state["status"] == "ended"
    assert state["records"] == 3, "earlier records must not be re-counted"


def test_a_half_written_line_is_not_consumed(tmp_path):
    """The writer flushes mid-record. Parsing the fragment would also advance
    the offset past bytes that are about to change, so the completed record is
    never read — silent, and invisible until someone counts."""
    d = tmp_path / "subagents"
    p = _write(d, [_assistant(_text("开始"))])
    with open(p, "a") as fh:
        fh.write('{"type": "assistant", "mess')
    prober = SubagentProber(d)
    assert prober.scan()[AID]["records"] == 1

    with open(p, "a") as fh:
        fh.write('age": {"role": "assistant", "content": '
                 '[{"type": "text", "text": "hi"}], "stop_reason": "end_turn"}}\n')
    state = prober.scan()[AID]

    assert state["records"] == 2
    assert state["status"] == "ended"


def test_a_truncated_file_is_re_read_from_scratch(tmp_path):
    d = tmp_path / "subagents"
    _write(d, [_assistant(_tool("t1", "Grep", pattern="x")),
               _user_result("t1"),
               _assistant(_text("a"), stop_reason="end_turn")])
    prober = SubagentProber(d)
    assert prober.scan()[AID]["records"] == 3

    _write(d, [_assistant(_tool("t1", "Grep", pattern="x"))])
    state = prober.scan()[AID]

    assert state["records"] == 1
    assert state["status"] == "running"


def test_several_agents_are_tracked_separately(tmp_path):
    """A turn can launch a batch; they must not merge into one progress line."""
    d = tmp_path / "subagents"
    _write(d, [_assistant(_tool("t1", "Grep", pattern="one"))], agent_id="aaa1")
    _write(d, [_assistant(_text("done"), stop_reason="end_turn")], agent_id="bbb2")
    state = SubagentProber(d).scan()

    assert state["aaa1"]["status"] == "running"
    assert state["aaa1"]["tool_arg"] == "one"
    assert state["bbb2"]["status"] == "ended"


def test_counts_and_timestamps_come_from_the_records(tmp_path):
    d = tmp_path / "subagents"
    _write(d, [
        _assistant(_tool("t1", "Bash", command="ls"), ts="2026-09-08T07:00:00Z"),
        _user_result("t1", ts="2026-09-08T07:00:05Z"),
        _assistant(_tool("t2", "Read", file_path="/x"), ts="2026-09-08T07:00:09Z"),
    ])
    state = SubagentProber(d).scan()[AID]

    assert state["records"] == 3
    assert state["tools"] == 2
    assert state["started"] == "2026-09-08T07:00:00Z"
    assert state["updated"] == "2026-09-08T07:00:09Z"


# ── the ending that carries no stop_reason ─────────────────────────────────
# 25 of 348 local transcripts end this way. Reporting them "running" forever
# was the bug: one real session showed a chip claiming two agents had been
# working for 287 hours, because the completion note never came (123 of 204)
# and the session it belonged to was still alive.

def test_prose_with_no_stop_reason_is_running_while_fresh(tmp_path):
    """The 10.5% case. Prose then a pause is not, by itself, an ending."""
    d = tmp_path / "subagents"
    _write(d, [_assistant(_text("查完了，结论如下…"))])

    assert SubagentProber(d).scan()[AID]["status"] == "running"


def test_prose_with_no_stop_reason_is_done_once_it_goes_quiet(tmp_path):
    """Of 29740 corpus gaps, 70 exceed ten minutes and only 7 follow a tail
    that already looks finished — the longest of those 7 being 900s. At this
    threshold the rule is wrong zero times across the corpus."""
    d = tmp_path / "subagents"
    _write(d, [_assistant(_text("查完了，结论如下…"), ts=_iso(-_QUIET_DONE_SEC - 60))])

    assert SubagentProber(d).scan()[AID]["status"] == "ended"


def test_quiet_alone_never_ends_an_agent_inside_a_tool_call(tmp_path):
    """The timeout this module exists to avoid. A single Bash legitimately
    runs 69 minutes, so an unanswered tool_use outranks any quiet period."""
    d = tmp_path / "subagents"
    _write(d, [
        _assistant(_tool("t1", "Bash", command="pytest"), ts=_iso(-6 * 3600)),
    ])

    state = SubagentProber(d).scan()[AID]
    assert state["status"] == "running"
    assert state["tool"] == "Bash"


def test_the_quiet_flip_is_emitted_without_the_file_being_touched(
    tmp_path, monkeypatch
):
    """`scan` returns None when nothing moved — but the quiet period elapsing
    moves nothing, so a mtime-only test would never ship the transition and
    the phone would hold its spinner until the next unrelated write."""
    d = tmp_path / "subagents"
    _write(d, [_assistant(_text("done"))])
    prober = SubagentProber(d)
    assert prober.scan()[AID]["status"] == "running"
    assert prober.scan() is None  # nothing moved, nothing to say

    # Advance only the clock. The file is not touched at all — no write, no
    # mtime change, nothing for a filesystem-shaped test to notice.
    monkeypatch.setattr(
        subagent_progress.time,
        "time",
        lambda: real_time() + _QUIET_DONE_SEC + 60,
    )
    state = prober.scan()
    assert state is not None
    assert state[AID]["status"] == "ended"


# ── an agent that died with its parent ─────────────────────────────────────

def test_an_agent_older_than_the_running_session_is_dead(tmp_path):
    """A subagent is an in-process child of claude. `subagents/` is cumulative
    for the life of the transcript — one real session had 45 files spanning
    eleven days and ten CSM rows — so anything last written before THIS row
    started belongs to a process that no longer exists."""
    d = tmp_path / "subagents"
    _write(d, [
        _assistant(_tool("t1", "Bash", command="sleep 900"), ts=_iso(-7200)),
    ])
    alive_since = datetime.now(UTC).timestamp() - 3600

    assert SubagentProber(d, alive_since).scan()[AID]["status"] == "ended"
    # …and with no such floor it is indistinguishable from a very long tool call.
    assert SubagentProber(d).scan()[AID]["status"] == "running"


def test_an_agent_writing_after_the_session_started_is_untouched(tmp_path):
    d = tmp_path / "subagents"
    _write(d, [_assistant(_tool("t1", "Bash", command="pytest"), ts=_iso(-60))])
    alive_since = datetime.now(UTC).timestamp() - 3600

    assert SubagentProber(d, alive_since).scan()[AID]["status"] == "running"


def test_a_deleted_transcript_stops_being_reported(tmp_path):
    """It also must not re-emit the same map on every tick forever, which is
    what comparing mtimes rather than the last returned state used to do."""
    d = tmp_path / "subagents"
    p = _write(d, [_assistant(_text("done"), stop_reason="end_turn")])
    _write(d, [_assistant(_text("x"), stop_reason="end_turn")], agent_id="bbb2")
    prober = SubagentProber(d)
    assert set(prober.scan()) == {AID, "bbb2"}

    p.unlink()
    assert set(prober.scan()) == {"bbb2"}
    assert prober.scan() is None

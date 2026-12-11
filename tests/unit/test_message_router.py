"""Unit tests for message_router.route_record."""
from __future__ import annotations

from csm.modules.agent.message_router import route_record


def test_user_text_message():
    obj = {
        "type": "user",
        "timestamp": "2026-06-24T00:00:00Z",
        "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]},
    }
    evs = route_record(obj)
    assert evs == [
        {"type": "user_message", "ts": "2026-06-24T00:00:00Z", "text": "hello"}
    ]


def test_assistant_mixed_text_and_tool_use():
    obj = {
        "type": "assistant",
        "timestamp": "2026-06-24T00:00:01Z",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "checking file"},
                {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file": "x"}},
            ],
        },
    }
    evs = route_record(obj)
    assert len(evs) == 2
    assert evs[0]["type"] == "assistant_text"
    assert evs[0]["text"] == "checking file"
    assert evs[1]["type"] == "tool_use_start"
    assert evs[1]["tool"] == "Read"
    assert evs[1]["tool_id"] == "toolu_1"


def test_tool_result_in_user_message():
    obj = {
        "type": "user",
        "timestamp": "2026-06-24T00:00:02Z",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"},
            ],
        },
    }
    evs = route_record(obj)
    assert evs == [
        {
            "type": "tool_use_result",
            "ts": "2026-06-24T00:00:02Z",
            "tool_id": "toolu_1",
            "ok": True,
            "preview": "ok",
        }
    ]


def test_tool_result_error_flag():
    obj = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_2",
                    "content": "EISDIR",
                    "is_error": True,
                },
            ],
        },
    }
    evs = route_record(obj)
    assert evs[0]["ok"] is False
    assert evs[0]["preview"] == "EISDIR"


def test_string_content_treated_as_text():
    obj = {
        "type": "user",
        "message": {"role": "user", "content": "plain string"},
    }
    evs = route_record(obj)
    assert evs == [{"type": "user_message", "ts": "", "text": "plain string"}]


def test_empty_text_block_skipped():
    obj = {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": ""}]},
    }
    assert route_record(obj) == []


def test_unknown_record_ignored():
    assert route_record({"type": "weird"}) == []
    assert route_record({}) == []
    assert route_record({"type": "user", "message": "not a dict"}) == []  # type: ignore


def test_summary_record_emits_system_note():
    obj = {"type": "summary", "timestamp": "t", "summary": "session compaction"}
    evs = route_record(obj)
    assert evs == [
        {"type": "system_note", "ts": "t", "text": "session compaction"}
    ]


def test_tool_result_list_content_joined():
    obj = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "t",
                    "content": [
                        {"type": "text", "text": "line1"},
                        {"type": "text", "text": "line2"},
                    ],
                }
            ],
        },
    }
    evs = route_record(obj)
    assert evs[0]["preview"] == "line1\nline2"


# ---------------------------------------------------------------------------
# Machine-injected role-"user" records
#
# Claude files a skill's preamble, the post-compaction recap, the
# auto-continue nudge, a subagent's completion report and the Esc-interrupt
# marker under role "user". They are the user's ROLE but not the user's WORDS,
# so the mobile jump rail filled with dots pointing at text the user never
# wrote. All of it is flagged structurally, which is what we key on —
# string-matching the English would rot on the next CLI release.
#
# Replaying the 49 local transcripts: 846 records survived the rail's own
# filters, 88 of them (10%) were not typed by anyone — 73 task-notifications
# and 15 interrupt markers.
# ---------------------------------------------------------------------------


def _user(text: str, **top) -> dict:
    return {"timestamp": "2026-08-25T00:00:00Z", "type": "user",
            "message": {"role": "user", "content": text}, **top}


def test_is_meta_user_record_is_marked_injected():
    """`isMeta` covers a skill preamble and the auto-continue nudge."""
    out = route_record(_user("Continue from where you left off.", isMeta=True))

    assert len(out) == 1
    assert out[0]["type"] == "user_message"
    assert out[0]["injected"] is True


def test_compact_summary_is_marked_injected():
    out = route_record(_user(
        "This session is being continued from a previous conversation…",
        isCompactSummary=True, isVisibleInTranscriptOnly=True,
    ))

    assert out[0]["injected"] is True


def test_a_typed_message_carries_no_injected_key():
    """Absence, not `False` — every existing consumer reads this event shape
    and a new always-present key is a needless contract change."""
    out = route_record(_user("我们现在要进行agent infra的调优"))

    assert out[0]["type"] == "user_message"
    assert "injected" not in out[0]


def test_injected_text_is_still_rendered():
    """Marked, not dropped: it IS part of the transcript, and hiding the
    compaction recap would lose the only in-chat trace of a context reset."""
    out = route_record(_user("Base directory for this skill: /x", isMeta=True))

    assert out[0]["text"] == "Base directory for this skill: /x"


# ---------------------------------------------------------------------------
# `<task-notification>` — a subagent / background command reporting back
#
# Biggest single source of noise in the mobile chat: 390 in the local corpus,
# median 385 chars and up to 12KB of XML envelope, filed under role "user" and
# rendered verbatim as if the user had typed it. Collapsed to the one line that
# carries meaning, and re-attributed to the system.
# ---------------------------------------------------------------------------

def _task_notification(summary: str, status: str = "completed",
                       result: str = "…", **top) -> dict:
    return _user(
        f"<task-notification>\n"
        f"<task-id>ac68cd85f4463626b</task-id>\n"
        f"<tool-use-id>toolu_01QfKovNEt7P1p7XXn4kNDeV</tool-use-id>\n"
        f"<output-file>/tmp/claude-1001/x/tasks/ac68cd85f4463626b.output</output-file>\n"
        f"<status>{status}</status>\n"
        f"<summary>{summary}</summary>\n"
        f"<note>A task-notification fires each time this agent stops…</note>\n"
        f"<result>{result}</result>\n"
        f"</task-notification>",
        origin={"kind": "task-notification"}, **top,
    )


def test_task_notification_collapses_to_a_one_line_system_note():
    """Shaped as CLI 2.1.112 writes it — `origin` and no promptSource, the only
    signal on 268 records. The envelope's task-id / output-file / boilerplate
    note / multi-KB result are all plumbing the user cannot act on."""
    out = route_record(_task_notification('Agent "Brain 代码架构设计" finished'))

    assert len(out) == 1
    # Exact, not a subset: `text` is everything the user reads, and the two id
    # fields are the entire machine-readable half. Anything else appearing here
    # would be envelope plumbing leaking back into the feed.
    assert out[0] == {
        "type": "system_note",
        "ts": "2026-08-25T00:00:00Z",
        "text": 'Agent "Brain 代码架构设计" finished',
        "tool_id": "toolu_01QfKovNEt7P1p7XXn4kNDeV",
        "task_status": "completed",
    }


def test_task_notification_from_a_newer_cli_collapses_too():
    """2.1.233 adds promptSource alongside `origin`."""
    out = route_record(_task_notification(
        'Background command "Monitor" completed (exit code 0)',
        promptSource="system", permissionMode="bypassPermissions",
    ))

    assert out[0]["text"] == 'Background command "Monitor" completed (exit code 0)'


def test_a_task_that_did_not_complete_says_so():
    """`<summary>` reads like success regardless, so a subagent that was killed
    would otherwise be indistinguishable from one that finished — in the text
    AND in the styling. The frontend supplies its own `level` in tests, so
    without this the router could stop emitting it and the warning colour would
    just quietly never appear again."""
    out = route_record(_task_notification('Agent "審閱" finished', status="failed"))

    assert out[0]["text"] == 'Agent "審閱" finished [failed]'
    assert out[0]["level"] == "warning"


def test_a_completed_task_carries_no_level():
    """96% of these notes are routine. Absence is what keeps them quiet — if
    every note carried a level the rare real failure would stop standing out."""
    out = route_record(_task_notification('Agent "X" finished'))

    assert "level" not in out[0]


def test_task_notification_never_becomes_a_user_message():
    """The point of the change: not attributed to the user, so it renders in
    the muted system style and the jump rail skips it on role alone."""
    out = route_record(_task_notification("whatever"))

    assert [e["type"] for e in out] == ["system_note"]


def test_quoting_a_task_notification_is_still_my_message():
    """Recognition is by `origin.kind`, not by matching the text — otherwise
    asking about a notification would replace your question with its summary."""
    out = route_record(_user(
        "<task-notification><summary>Agent finished</summary></task-notification>"
        " 这个是怎么来的?"))

    assert out[0]["type"] == "user_message"
    assert "injected" not in out[0]


def test_an_unrecognised_origin_kind_defaults_to_not_mine():
    """Forward-looking, and labelled as such: "task-notification" is the only
    non-human kind that exists today and it is intercepted above, so this arm
    catches nothing in the current corpus. It stays because 2.1.112 proved a
    release can ship an `origin` with no `promptSource` beside it — a new kind
    arriving that way must default off the rail, not onto it."""
    out = route_record(_user("Some future injection.",
                             origin={"kind": "scheduled-reminder"}))

    assert out[0]["injected"] is True


def test_sdk_driven_prompt_is_marked_injected():
    """`claude -p` / agent-authored prompts arrive with promptSource="sdk" and
    no `origin` at all, so the promptSource arm has to stand on its own."""
    out = route_record(_user("Review the emitted YAML.", promptSource="sdk"))

    assert out[0]["injected"] is True


def test_queued_message_is_mine():
    """Typed while a turn was still running, so the CLI parks it as "queued".
    Still my words — an allowlist that only accepted "typed" would silently
    drop these from the rail."""
    out = route_record(_user("先别急，等一下", promptSource="queued"))

    assert "injected" not in out[0]


def test_interrupt_marker_is_not_a_message():
    """Pressing Esc is an action, not something to navigate to. Current CLI
    tags the record; pre-2.1.233 records carry nothing but the literal."""
    tagged = route_record(_user("[Request interrupted by user]",
                                interruptedMessageId="msg_011CeKboB4CX"))
    legacy = route_record(_user("[Request interrupted by user for tool use]"))

    assert tagged[0]["injected"] is True
    assert legacy[0]["injected"] is True


def test_quoting_the_interrupt_marker_is_still_my_message():
    """Full-string equality, not a prefix — otherwise asking about the marker
    costs you the rail node for the question."""
    out = route_record(_user(
        "[Request interrupted by user] 这条是怎么产生的？"))

    assert "injected" not in out[0]


def test_pre_provenance_records_are_still_mine():
    """CLI 2.1.112 wrote no `origin` / `promptSource` at all — 511 of the 1058
    role-user records in the local corpus. Requiring a positive
    promptSource=="typed" would have emptied the rail on all older history."""
    out = route_record(_user("你看看现在的mobile功能",
                             userType="external", entrypoint="cli"))

    assert "injected" not in out[0]


# ── subagent launch results ────────────────────────────────────────────────
# Shapes below are copied from real records in the local corpus, not invented:
# the `Agent` tool's result is filed as a role-"user" record whose content is
# one tool_result block and whose top-level `toolUseResult` names the subagent.

def _agent_launch_result(**tur_overrides):
    tur = {
        "isAsync": True,
        "status": "async_launched",
        "agentId": "a28c0f0ac544b01a9",
        "description": "Adversarial methodology review",
        "resolvedModel": "claude-opus-5[1m]",
        "prompt": "你是一位量化研究方法论的严格审稿人…",
        "outputFile": "/tmp/claude-1001/-x/tasks/a28c0f0ac544b01a9.output",
        "canReadOutputFile": True,
    }
    tur.update(tur_overrides)
    return {
        "type": "user",
        "timestamp": "2026-09-08T07:39:34Z",
        "toolUseResult": tur,
        "message": {
            "role": "user",
            "content": [{
                "type": "tool_result",
                "tool_use_id": "toolu_01C2eVwtAvsto4MHzdjazhRY",
                "content": "Async agent launched successfully. …agentId: a28c0f0ac544b01a9",
            }],
        },
    }


def test_agent_launch_carries_the_subagent_pointer():
    """`toolUseResult.agentId` is the only link from a transcript to the
    subagent transcript it spawned — the content block is launch metadata."""
    ev = route_record(_agent_launch_result())[0]

    assert ev["agent_id"] == "a28c0f0ac544b01a9"
    assert ev["agent_desc"] == "Adversarial methodology review"
    assert ev["agent_model"] == "claude-opus-5[1m]"
    assert ev["agent_launch_status"] == "async_launched"
    assert ev["agent_async"] is True


def test_the_pointer_survives_a_rename_of_the_tool():
    """The tool was `Task` and is now `Agent`. Nothing here reads the name, so
    the next rename must not quietly break subagent navigation."""
    for _name in ("Task", "Agent", "SomethingElse"):
        ev = route_record(_agent_launch_result())[0]
        assert "agent_id" in ev


def test_an_ordinary_tool_result_gains_no_subagent_fields():
    """A consumer decides "is this a subagent card?" by presence, so an
    ordinary Read/Bash result must stay exactly as it was."""
    obj = {
        "type": "user",
        "timestamp": "2026-06-24T00:00:02Z",
        "toolUseResult": {"filenames": ["a.py"], "numFiles": 1},
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"},
            ],
        },
    }
    assert route_record(obj) == [{
        "type": "tool_use_result", "ts": "2026-06-24T00:00:02Z",
        "tool_id": "toolu_1", "ok": True, "preview": "ok",
    }]


def test_a_string_tool_use_result_does_not_crash():
    """53 of 1155 local records file a bare string under `toolUseResult`."""
    obj = {
        "type": "user",
        "timestamp": "2026-06-24T00:00:02Z",
        "toolUseResult": "  ",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
        },
    }
    ev = route_record(obj)[0]
    assert "agent_id" not in ev


def test_two_tool_results_in_one_record_get_no_pointer():
    """`toolUseResult` names no block, so with more than one it cannot be
    attributed — guessing would hang a subagent card on the wrong tool."""
    obj = _agent_launch_result()
    obj["message"]["content"].append(
        {"type": "tool_result", "tool_use_id": "toolu_other", "content": "ok"}
    )
    evs = route_record(obj)

    assert len(evs) == 2
    assert all("agent_id" not in e for e in evs)


def _sync_agent_result(**tur_overrides):
    """The OTHER shape: filed when the agent finished, so it carries stats and
    no `isAsync` / `description` / `resolvedModel`. 124 of 328 local launches."""
    tur = {
        "agentId": "a742cbb4c2195dc82",
        "agentType": "Explore",
        "status": "completed",
        "content": [{"type": "text", "text": "找到三处。"}],
        "prompt": "找出所有 isSidechain 的处理",
        "totalDurationMs": 120483,
        "totalTokens": 48211,
        "totalToolUseCount": 17,
        "usage": {},
        "toolStats": {},
    }
    tur.update(tur_overrides)
    return {
        "type": "user",
        "timestamp": "2026-09-08T03:18:00Z",
        "toolUseResult": tur,
        "message": {
            "role": "user",
            "content": [{
                "type": "tool_result", "tool_use_id": "toolu_sync", "is_error": False,
                "content": [{"type": "text", "text": "找到三处。"}],
            }],
        },
    }


def test_a_finished_subagent_reports_its_own_stats():
    """A sync result lands at completion, so duration and step count are
    already known — that card needs no progress feed to say "✓ 2m0s"."""
    ev = route_record(_sync_agent_result())[0]

    assert ev["agent_id"] == "a742cbb4c2195dc82"
    assert ev["agent_type"] == "Explore"
    assert ev["agent_async"] is False
    assert ev["agent_duration_ms"] == 120483
    assert ev["agent_tool_count"] == 17


def test_neither_shape_borrows_the_others_fields():
    """The two payloads share only three keys. Reading one shape's field off
    the other is how a card ends up claiming a duration of `None`."""
    launched = route_record(_agent_launch_result())[0]
    finished = route_record(_sync_agent_result())[0]

    assert "agent_duration_ms" not in launched
    assert "agent_type" not in launched      # lives on the tool_use side there
    assert "agent_model" not in finished
    assert "agent_desc" not in finished


def test_missing_optional_stats_are_omitted_not_none():
    """`resolvedModel` is absent on 67 of 204 async launches and `toolStats`
    on 3 of 124 sync ones — absent must stay absent, never a null field the
    client has to special-case."""
    ev = route_record(_agent_launch_result(resolvedModel=None))[0]
    assert "agent_model" not in ev

    ev2 = route_record(_sync_agent_result(totalToolUseCount=True))[0]
    assert "agent_tool_count" not in ev2, "bool is an int; True is not 1 step"


def test_a_finished_async_agent_names_the_card_it_belongs_to():
    """An async subagent's tool_result is filed at LAUNCH, so this notification
    is the only record in the parent transcript that says it stopped. Without
    the tool-use-id there is nothing to hang that on and the card would have to
    be polled just to learn it ended."""
    out = route_record(_task_notification("Agent finished", status="completed"))

    assert out[0]["tool_id"] == "toolu_01QfKovNEt7P1p7XXn4kNDeV"
    assert out[0]["task_status"] == "completed"


def test_a_killed_agent_reports_its_status_separately_from_its_text():
    """The glyph reads `task_status`; the sentence reads `text`. Deriving the
    glyph by parsing the sentence back out is how "[killed]" ends up rendered
    as success."""
    out = route_record(_task_notification("Agent finished", status="killed"))

    assert out[0]["task_status"] == "killed"
    assert out[0]["level"] == "warning"
    assert out[0]["text"].endswith("[killed]")


def test_a_notification_without_a_tool_use_id_still_renders():
    """1 of 355 local notifications carries no tool-use-id. It has no card to
    attach to, which is not a reason to drop the line."""
    n = _task_notification("Agent finished")
    n["message"]["content"] = n["message"]["content"].replace(
        "<tool-use-id>toolu_01QfKovNEt7P1p7XXn4kNDeV</tool-use-id>\n", ""
    )
    out = route_record(n)

    assert out[0]["text"] == "Agent finished"
    assert "tool_id" not in out[0]

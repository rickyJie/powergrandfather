"""Visible rollout messages, excluding Codex's injected context and team mail."""
import json
from typing import Any

_LEGACY_INJECTED_ENVELOPES = (
    ("<recommended_plugins>", "</recommended_plugins>"),
    ("<environment_context>", "</environment_context>"),
    ("<codex_internal_context", "</codex_internal_context>"),
    ("<turn_aborted>", "</turn_aborted>"),
)


def _legacy_injected_user_text(text: str) -> bool:
    """Recognize injected envelopes from rollouts written before kinds.

    Those releases put only ``turn_id`` in metadata for both typed input and
    injected context, so absence of ``content_item_kinds`` is not provenance.
    Match complete Codex-owned envelopes instead, keeping ordinary legacy user
    messages visible.
    """
    stripped = text.strip()
    if (stripped.startswith("# AGENTS.md instructions")
            and "<INSTRUCTIONS>" in stripped
            and stripped.endswith("</INSTRUCTIONS>")):
        return True
    return any(
        stripped.startswith(start) and stripped.endswith(end)
        for start, end in _LEGACY_INJECTED_ENVELOPES
    )


def codex_question_replies(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Recognize the explicit host reply envelope; never infer from prose."""
    start, end = "<send_user_message_question_reply>", "</send_user_message_question_reply>"
    stripped = text.strip()
    if not stripped.startswith(start) or not stripped.endswith(end):
        return text, []
    try:
        answers = json.loads(stripped[len(start):-len(end)])
    except (ValueError, TypeError):
        return text, []
    if not isinstance(answers, list):
        return text, []
    replies = []
    display = []
    for answer in answers:
        if not isinstance(answer, dict):
            continue
        identity = answer.get("questionItemId")
        if isinstance(identity, str):
            try:
                identity = json.loads(identity)
            except ValueError:
                continue
        if (not isinstance(identity, list) or len(identity) != 3
                or not isinstance(identity[0], str)
                or identity[0].rsplit(".", 1)[-1] not in ("request_user_input", "request_user_input_async")
                or not isinstance(identity[1], str) or not isinstance(identity[2], int)):
            continue
        replies.append({"tool_id": identity[1], "question_index": identity[2]})
        display.append(str(answer.get("answer", "")))
    return ("\n".join(display), replies) if replies else (text, [])


def visible_codex_message(payload: dict[str, Any]) -> dict[str, Any] | None:
    role = payload.get("role")
    if role not in ("user", "assistant"):
        return None
    if role == "assistant" and payload.get("phase") not in (None, "commentary", "final_answer"):
        return None
    meta = payload.get("internal_chat_message_metadata_passthrough") or {}
    if not isinstance(meta, dict):
        meta = {}
    content = payload.get("content")
    if not isinstance(content, list):
        return None
    kinds = meta.get("content_item_kinds")
    parts = []
    for i, block in enumerate(content):
        if not isinstance(block, dict) or block.get("type") not in ("input_text", "output_text", "text", "Text"):
            continue
        if role == "user" and isinstance(kinds, list):
            if i >= len(kinds) or kinds[i] != "user.text":
                continue
        text = block.get("text")
        if isinstance(text, str):
            if role == "user" and not isinstance(kinds, list) and _legacy_injected_user_text(text):
                continue
            parts.append(text)
    text = "\n".join(parts)
    if not text or payload.get("isMeta") or payload.get("isCompactSummary"):
        return None
    text, replies = codex_question_replies(text) if role == "user" else (text, [])
    return {"type": "user_message" if role == "user" else "assistant_text",
            "text": text, "message_id": payload.get("id"),
            "turn_id": meta.get("turn_id") or payload.get("turn_id"),
            "phase": payload.get("phase"), "question_replies": replies}

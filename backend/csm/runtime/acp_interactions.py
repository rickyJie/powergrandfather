"""Durable ACP permission and question requests for one runtime binding."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from jsonschema import Draft202012Validator, SchemaError, ValidationError

from csm.models import RuntimeInteraction
from csm.runtime.acp_client import AcpProtocolError, AcpRemoteError
from csm.runtime.contracts import InteractionState
from csm.runtime.store import ConversationStore, StaleInteraction

PendingCallback = Callable[[RuntimeInteraction], Awaitable[None]]

_INTERACTIVE_METHODS = frozenset({
    "session/request_permission",
    "elicitation/create",
    "cursor/ask_question",
    "cursor/create_plan",
})


class AcpInteractionBroker:
    """Bridge one ACP request to a CSM interaction and a user decision."""

    def __init__(
        self,
        store: ConversationStore,
        *,
        conversation_id: str,
        binding_id: str,
        runtime_epoch: int,
        external_session_id: str | None,
        on_pending: PendingCallback | None = None,
    ) -> None:
        self._store = store
        self.conversation_id = conversation_id
        self.binding_id = binding_id
        self.runtime_epoch = runtime_epoch
        self.external_session_id = external_session_id
        self._on_pending = on_pending
        self._request_seq = 0
        self._turn_cancelled = False
        self._pending: dict[
            str, tuple[asyncio.Future[dict[str, Any]], str, dict[str, Any]]
        ] = {}

    def bind_external_session_id(self, session_id: str) -> None:
        if self.external_session_id is not None and self.external_session_id != session_id:
            raise AcpProtocolError("interaction broker session id changed")
        for _future, _method, params in self._pending.values():
            targeted = params.get("sessionId")
            if targeted is not None and targeted != session_id:
                raise AcpProtocolError("interaction targeted another ACP session")
        self.external_session_id = session_id

    async def handle_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method not in _INTERACTIVE_METHODS:
            raise AcpRemoteError(-32601, f"method not supported: {method}")
        if method == "elicitation/create" and params.get("mode", "form") != "form":
            raise AcpRemoteError(-32602, "only ACP form elicitation is supported")
        targeted = params.get("sessionId")
        if method in {"session/request_permission", "elicitation/create"} and not targeted:
            raise AcpProtocolError(f"{method} has no sessionId")
        if targeted is not None and not isinstance(targeted, str):
            raise AcpProtocolError("interaction sessionId must be a string")
        if targeted is not None and self.external_session_id is not None:
            if targeted != self.external_session_id:
                raise AcpProtocolError("interaction targeted another ACP session")
        if targeted is not None and self.external_session_id is None:
            # A request can precede session/new's response. Remember its id
            # even if the user answers before the final bind check runs.
            self.external_session_id = targeted
        self._request_seq += 1
        interaction = await self._store.create_interaction(
            conversation_id=self.conversation_id,
            binding_id=self.binding_id,
            runtime_epoch=self.runtime_epoch,
            external_request_id=f"acp-request:{self._request_seq}",
            kind=method,
            payload=dict(params),
        )
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[interaction.id] = (future, method, params)
        try:
            if self._turn_cancelled:
                await self.answer(
                    interaction.id,
                    revision=1,
                    response=self._cancel_response(method),
                )
            elif self._on_pending is not None:
                await self._on_pending(interaction)
            return await future
        finally:
            self._pending.pop(interaction.id, None)
            await self._store.expire_interaction(
                interaction.id,
                binding_id=self.binding_id,
                runtime_epoch=self.runtime_epoch,
            )

    async def answer(
        self,
        interaction_id: str,
        *,
        revision: int,
        response: dict[str, Any],
    ) -> RuntimeInteraction:
        pending = self._pending.get(interaction_id)
        if pending is None or pending[0].done():
            raise StaleInteraction("interaction is no longer awaiting an ACP response")
        future, method, params = pending
        self._validate_response(method, params, response)
        state = self._answer_state(method, params, response)
        interaction = await self._store.answer_interaction(
            interaction_id,
            binding_id=self.binding_id,
            runtime_epoch=self.runtime_epoch,
            revision=revision,
            response=response,
            state=state,
        )
        if not future.done():
            future.set_result(response)
        return interaction

    @staticmethod
    def _answer_state(
        method: str, params: dict[str, Any], response: dict[str, Any]
    ) -> InteractionState:
        if method == "elicitation/create":
            return (
                InteractionState.ANSWERED if response["action"] == "accept"
                else InteractionState.DECLINED
            )
        outcome = response["outcome"]["outcome"]
        if method == "session/request_permission" and outcome == "selected":
            option = next(
                option for option in params["options"]
                if isinstance(option, dict)
                and option.get("optionId") == response["outcome"]["optionId"]
            )
            return (
                InteractionState.DECLINED
                if option.get("kind") in {"reject_once", "reject_always"}
                else InteractionState.ANSWERED
            )
        return (
            InteractionState.DECLINED
            if outcome in {"cancelled", "rejected", "skipped"}
            else InteractionState.ANSWERED
        )

    @staticmethod
    def _validate_response(
        method: str, params: dict[str, Any], response: dict[str, Any]
    ) -> None:
        if not isinstance(response, dict) or not response:
            raise ValueError("ACP interaction response must be a nonempty object")
        if method == "elicitation/create":
            if response.get("action") not in {"accept", "decline", "cancel"}:
                raise ValueError("elicitation action must be accept, decline or cancel")
            if response["action"] == "accept" and not isinstance(
                response.get("content"), dict
            ):
                raise ValueError("accepted elicitation needs object content")
            if response["action"] == "accept":
                schema = params.get("requestedSchema")
                if not isinstance(schema, dict):
                    raise ValueError("elicitation request has no object schema")
                try:
                    Draft202012Validator.check_schema(schema)
                    Draft202012Validator(schema).validate(response["content"])
                except (SchemaError, ValidationError) as exc:
                    raise ValueError(f"elicitation answer does not match schema: {exc.message}") from exc
            return
        outcome = response.get("outcome")
        if not isinstance(outcome, dict):
            raise ValueError("ACP interaction outcome must be an object")
        kind = outcome.get("outcome")
        if method == "session/request_permission":
            if kind == "cancelled":
                return
            if kind != "selected":
                raise ValueError("permission outcome must be selected or cancelled")
            options = params.get("options")
            if not isinstance(options, list):
                raise ValueError("permission request has no offered choices")
            allowed = {
                option.get("optionId") for option in options
                if isinstance(option, dict)
                and isinstance(option.get("optionId"), str)
                and option.get("optionId")
            }
            if not isinstance(outcome.get("optionId"), str) or outcome["optionId"] not in allowed:
                raise ValueError("permission option is not in the offered choices")
            return
        if method == "cursor/create_plan":
            if kind not in {"accepted", "rejected", "cancelled"}:
                raise ValueError("plan outcome must be accepted, rejected or cancelled")
            return
        if kind in {"skipped", "cancelled"}:
            return
        if kind != "answered":
            raise ValueError("question outcome must be answered, skipped or cancelled")
        questions = params.get("questions")
        answers = outcome.get("answers")
        if not isinstance(questions, list) or not isinstance(answers, list):
            raise ValueError("question response must contain answers")
        offered = {q.get("id"): q for q in questions if isinstance(q, dict)}
        seen: set[str] = set()
        for answer in answers:
            if not isinstance(answer, dict) or answer.get("questionId") not in offered:
                raise ValueError("answer refers to an unknown question")
            question_id = answer["questionId"]
            if question_id in seen:
                raise ValueError("question was answered more than once")
            seen.add(question_id)
            chosen = answer.get("selectedOptionIds")
            if not isinstance(chosen, list) or not all(
                isinstance(option_id, str) for option_id in chosen
            ) or len(chosen) != len(set(chosen)):
                raise ValueError("selectedOptionIds must contain unique strings")
            question = offered[question_id]
            if not question.get("allowMultiple") and len(chosen) > 1:
                raise ValueError("question allows only one option")
            allowed = {
                option.get("id") for option in question.get("options", [])
                if isinstance(option, dict)
            }
            if not set(chosen) <= allowed:
                raise ValueError("answer selected an unknown option")
        if seen != set(offered):
            raise ValueError("all questions need an answer")

    async def cancel_pending(self) -> None:
        """Answer blocked agent requests when the user cancels a prompt."""
        self._turn_cancelled = True
        for interaction_id, (future, method, _params) in tuple(self._pending.items()):
            if future.done():
                continue
            try:
                await self.answer(
                    interaction_id,
                    revision=1,
                    response=self._cancel_response(method),
                )
            except StaleInteraction:
                continue

    def begin_turn(self) -> None:
        self._turn_cancelled = False

    @staticmethod
    def _cancel_response(method: str) -> dict[str, Any]:
        return (
            {"action": "cancel"} if method == "elicitation/create"
            else {"outcome": {"outcome": "cancelled"}}
        )

    async def close(self) -> None:
        for future, _method, _params in tuple(self._pending.values()):
            if not future.done():
                future.set_exception(AcpRemoteError(-32800, "ACP runtime closed"))

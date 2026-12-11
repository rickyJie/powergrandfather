"""Project ordered ACP session updates into CSM's canonical conversation store.

An ACP load replays old notifications before replying. Projection keeps those
updates historical and assigns the same deterministic item slots that a live
prompt used, so reopening a process cannot duplicate already stored messages.
"""
from __future__ import annotations

import json
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from csm.runtime.acp_client import AcpProtocolError
from csm.runtime.contracts import (
    IngestMode,
    ItemMutation,
    ItemOperation,
    ItemPhase,
    SourceIdentity,
    TurnState,
)
from csm.runtime.store import ConversationStore, ExistingItemSnapshot


@dataclass
class _ProjectedItem:
    id: str
    turn_id: str | None
    kind: str
    role: str | None
    content: dict[str, Any] = field(default_factory=dict)
    phase: ItemPhase = ItemPhase.STREAMING
    revision: int = 0
    source_ref: str | None = None


class AcpProjection:
    """Ordered, binding-local ACP update normalizer."""

    def __init__(
        self,
        store: ConversationStore,
        *,
        conversation_id: str,
        binding_id: str,
        runtime_epoch: int,
        external_session_id: str | None,
        historical: bool,
        existing_item_ids: set[str],
        existing_acp_items: list[ExistingItemSnapshot],
        existing_turn_ids: set[str],
    ) -> None:
        self._store = store
        self.conversation_id = conversation_id
        self.binding_id = binding_id
        self.runtime_epoch = runtime_epoch
        self.external_session_id = external_session_id
        self.historical = historical
        self._existing_item_ids = existing_item_ids
        self._matched_history_ids: set[str] = set()
        self._extra_history_index = 0
        self._history_by_ref: dict[
            tuple[str, str | None, str], deque[ExistingItemSnapshot]
        ] = {}
        self._history_by_ref_content: dict[
            tuple[str, str | None, str, str], deque[ExistingItemSnapshot]
        ] = {}
        self._history_by_content: dict[
            tuple[str, str | None, str], deque[ExistingItemSnapshot]
        ] = {}
        self._history_without_ref: dict[
            tuple[str, str | None, str], deque[ExistingItemSnapshot]
        ] = {}
        for old in existing_acp_items:
            content_key = (old.kind, old.role, self._content_key(old.content))
            self._history_by_content.setdefault(content_key, deque()).append(old)
            if old.source_ref:
                ref_key = (old.kind, old.role, old.source_ref)
                self._history_by_ref.setdefault(ref_key, deque()).append(old)
                exact_key = (*ref_key, content_key[2])
                self._history_by_ref_content.setdefault(exact_key, deque()).append(old)
            else:
                self._history_without_ref.setdefault(content_key, deque()).append(old)
        self._existing_turn_ids = existing_turn_ids
        self._created_history_turn_ids: set[str] = set()
        self._startup_updates: list[tuple[str, dict[str, Any]]] = []
        self._slot_index = 0
        self._turn_index = 0
        self._turn_id: str | None = None
        self._active_message: _ProjectedItem | None = None
        self._active_message_id: str | None = None
        self._tools: dict[str, _ProjectedItem] = {}
        self._plan: _ProjectedItem | None = None
        self._cursor_plans: dict[str, _ProjectedItem] = {}
        self._submitted_user = False
        self._apply_seq = 0

    @classmethod
    async def create(
        cls,
        store: ConversationStore,
        *,
        conversation_id: str,
        binding_id: str,
        runtime_epoch: int,
        external_session_id: str | None = None,
        historical: bool = False,
    ) -> AcpProjection:
        existing = await store.existing_item_ids(conversation_id) if historical else set()
        existing_acp = await store.existing_acp_items(conversation_id) if historical else []
        existing_turns = await store.existing_turn_ids(conversation_id) if historical else set()
        return cls(
            store,
            conversation_id=conversation_id,
            binding_id=binding_id,
            runtime_epoch=runtime_epoch,
            external_session_id=external_session_id,
            historical=historical,
            existing_item_ids=existing,
            existing_acp_items=existing_acp,
            existing_turn_ids=existing_turns,
        )

    def _stable_id(self, category: str, index: int) -> str:
        return str(uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"csm-acp:{self.conversation_id}:{category}:{index}",
        ))

    def _next_item(
        self, kind: str, role: str | None, *, source_ref: str | None = None
    ) -> _ProjectedItem:
        self._slot_index += 1
        return _ProjectedItem(
            id=self._stable_id("item", self._slot_index),
            turn_id=self._turn_id,
            kind=kind,
            role=role,
            source_ref=source_ref,
        )

    async def _start_turn(self) -> None:
        await self._flush_turn_metadata()
        self._turn_index += 1
        self._turn_id = self._stable_id("turn", self._turn_index)
        if not self.historical:
            await self._store.ensure_turn(
                turn_id=self._turn_id,
                conversation_id=self.conversation_id,
                binding_id=self.binding_id,
                runtime_epoch=self.runtime_epoch,
                historical=False,
            )
        self._plan = None
        self._cursor_plans = {}
        self._tools = {}

    async def _flush_turn_metadata(self) -> None:
        if not self.historical:
            return
        for tool in self._tools.values():
            if tool.phase is ItemPhase.STREAMING:
                tool.phase = ItemPhase.INTERRUPTED
            await self._persist(tool)
        if self._plan is not None:
            await self._persist(self._plan)
        for plan in self._cursor_plans.values():
            await self._persist(plan)

    async def bind_external_session_id(self, session_id: str) -> None:
        if not session_id:
            raise ValueError("external ACP session id is required")
        if self.external_session_id is not None and session_id != self.external_session_id:
            raise AcpProtocolError("ACP runtime was bound to a different session id")
        self.external_session_id = session_id
        queued, self._startup_updates = self._startup_updates, []
        for method, params in queued:
            await self.on_notification(method, params)

    async def on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method not in {
            "session/update", "cursor/update_todos", "cursor/task",
            "cursor/generate_image",
        }:
            return
        if self.external_session_id is None:
            if len(self._startup_updates) >= 256:
                raise AcpProtocolError("too many ACP updates before session/new response")
            self._startup_updates.append((method, params))
            return
        if method == "session/update":
            await self._on_update(params)
        elif method == "cursor/update_todos":
            await self._cursor_todos(params)
        else:
            await self._cursor_tool(method, params)

    async def _on_update(self, params: dict[str, Any]) -> None:
        if params.get("sessionId") != self.external_session_id:
            raise AcpProtocolError("ACP update targeted another session")
        update = params.get("update")
        if not isinstance(update, dict):
            raise AcpProtocolError("ACP session/update has no update object")
        kind = update.get("sessionUpdate")
        if kind in {"user_message_chunk", "agent_message_chunk", "agent_thought_chunk"}:
            await self._message_chunk(kind, update)
        elif kind in {"tool_call", "tool_call_update"}:
            await self._tool_update(update)
        elif kind == "plan":
            await self._plan_update(update)
        # Configuration, commands and usage are runtime metadata, not chat
        # items. The runtime owner can consume them independently.

    @staticmethod
    def _chunk_text(update: dict[str, Any]) -> str:
        content = update.get("content")
        if isinstance(content, dict) and content.get("type") == "text":
            return str(content.get("text") or "")
        # Older ACP agents placed text directly on the update.
        return str(update.get("text") or "")

    async def _message_chunk(self, kind: str, update: dict[str, Any]) -> None:
        if kind == "user_message_chunk" and not self.historical and self._submitted_user:
            return  # The submitted text was durably recorded before dispatch.
        role = "user" if kind == "user_message_chunk" else "assistant"
        item_kind = "thought" if kind == "agent_thought_chunk" else "message"
        raw_id = update.get("messageId")
        message_id = raw_id if isinstance(raw_id, str) and raw_id else None
        active = self._active_message
        if (
            active is None
            or active.role != role
            or active.kind != item_kind
            or (message_id is not None and message_id != self._active_message_id)
        ):
            await self._flush_message()
            if role == "user":
                await self._start_turn()
            elif self._turn_id is None:
                await self._start_turn()
            active = self._next_item(item_kind, role, source_ref=message_id)
            active.content = {"text": ""}
            self._active_message = active
            self._active_message_id = message_id
        content_block = update.get("content")
        if isinstance(content_block, dict) and content_block.get("type") != "text":
            # Keep non-text ACP content for history/UI projection. Text stays
            # in the familiar field used by existing conversation clients.
            active.content.setdefault("blocks", []).append(dict(content_block))
        else:
            active.content["text"] += self._chunk_text(update)
        if not self.historical:
            await self._persist(active)

    async def _flush_message(self, phase: ItemPhase = ItemPhase.COMPLETE) -> None:
        item = self._active_message
        if item is None:
            return
        item.phase = phase
        await self._persist(item)
        self._active_message = None
        self._active_message_id = None

    async def _tool_update(self, update: dict[str, Any]) -> None:
        await self._flush_message()
        if self._turn_id is None:
            await self._start_turn()
        raw_id = update.get("toolCallId")
        if not isinstance(raw_id, str) or not raw_id:
            raise AcpProtocolError("ACP tool update has no toolCallId")
        item = self._tools.get(raw_id)
        if item is None:
            item = self._next_item("tool", "assistant", source_ref=raw_id)
            self._tools[raw_id] = item
        item.content.update({
            key: value for key, value in update.items()
            if key != "sessionUpdate" and value is not None
        })
        status = update.get("status")
        if status == "completed":
            item.phase = ItemPhase.COMPLETE
        elif status == "failed":
            item.phase = ItemPhase.FAILED
        if not self.historical:
            await self._persist(item)

    async def _plan_update(self, update: dict[str, Any]) -> None:
        await self._flush_message()
        if self._turn_id is None:
            await self._start_turn()
        if self._plan is None:
            self._plan = self._next_item("plan", "assistant")
        self._plan.content = dict(update)
        self._plan.phase = ItemPhase.COMPLETE
        if not self.historical:
            await self._persist(self._plan)

    async def _cursor_todos(self, params: dict[str, Any]) -> None:
        tool_id = params.get("toolCallId")
        if not isinstance(tool_id, str) or not tool_id:
            raise AcpProtocolError("cursor/update_todos has no toolCallId")
        todos = params.get("todos")
        if not isinstance(todos, list):
            raise AcpProtocolError("cursor/update_todos has no todos list")
        await self._flush_message()
        if self._turn_id is None:
            await self._start_turn()
        plan = self._cursor_plans.get(tool_id)
        if plan is None:
            plan = self._next_item("plan", "assistant", source_ref=tool_id)
            plan.content = {"source": "cursor/update_todos", "toolCallId": tool_id}
            self._cursor_plans[tool_id] = plan
        previous = plan.content.get("todos")
        if params.get("merge") and isinstance(previous, list):
            merged = {
                item["id"]: item for item in previous
                if isinstance(item, dict) and isinstance(item.get("id"), str)
            }
            for item in todos:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    merged[item["id"]] = item
            plan.content["todos"] = list(merged.values())
        else:
            plan.content["todos"] = list(todos)
        plan.phase = ItemPhase.COMPLETE
        if not self.historical:
            await self._persist(plan)

    async def _cursor_tool(self, method: str, params: dict[str, Any]) -> None:
        tool_id = params.get("toolCallId")
        if not isinstance(tool_id, str) or not tool_id:
            raise AcpProtocolError(f"{method} has no toolCallId")
        await self._tool_update({
            "sessionUpdate": "tool_call_update",
            "toolCallId": tool_id,
            "title": params.get("description") or method,
            "status": "completed",
            "cursorMethod": method,
            "cursorPayload": dict(params),
        })

    @staticmethod
    def _content_key(content: dict[str, Any]) -> str:
        return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def _matching_history_item(
        self, item: _ProjectedItem
    ) -> ExistingItemSnapshot | None:
        content_key = (item.kind, item.role, self._content_key(item.content))
        if item.source_ref:
            ref_key = (item.kind, item.role, item.source_ref)
            buckets = (
                self._history_by_ref_content.get((*ref_key, content_key[2])),
                self._history_by_ref.get(ref_key),
                self._history_without_ref.get(content_key),
            )
        else:
            buckets = (self._history_by_content.get(content_key),)
        for bucket in buckets:
            if bucket is None:
                continue
            while bucket and bucket[0].id in self._matched_history_ids:
                bucket.popleft()
            if bucket:
                return bucket[0]
        return None

    async def _persist(self, item: _ProjectedItem) -> None:
        if self.historical:
            matched = self._matching_history_item(item)
            if matched is not None:
                can_reconcile = (
                    matched.source_ref is not None
                    and matched.source_ref == item.source_ref
                    and matched.phase in {
                        ItemPhase.STREAMING.value, ItemPhase.INTERRUPTED.value,
                    }
                    and item.phase in {
                        ItemPhase.COMPLETE, ItemPhase.FAILED, ItemPhase.CANCELLED,
                    }
                )
                divergent = False
                if item.kind in {"message", "thought"}:
                    old_text = str(matched.content.get("text") or "")
                    new_text = str(item.content.get("text") or "")
                    divergent = (
                        not new_text.startswith(old_text)
                        if can_reconcile else new_text != old_text
                    )
                self._matched_history_ids.add(matched.id)
                if divergent:
                    # A stable source ref is insufficient to overwrite a
                    # partial local record when its replayed text diverges.
                    # Preserve both and detach the new item from the old turn.
                    matched = None
                elif not can_reconcile:
                    return
                else:
                    item.id = matched.id
                    item.turn_id = matched.turn_id
                    item.revision = matched.revision
                    item.content = {**matched.content, **item.content}
            if matched is None:
                if item.turn_id in self._existing_turn_ids:
                    # A shifted replay cannot prove which old turn owns an item
                    # that was absent from CSM's first recording.
                    item.turn_id = None
                if item.id in self._existing_item_ids:
                    # A partial or reordered load may reuse a positional id for
                    # a different item. Keep both records without changing old.
                    while True:
                        self._extra_history_index += 1
                        item.id = self._stable_id("replay-extra", self._extra_history_index)
                        if item.id not in self._existing_item_ids:
                            break
                if (
                    item.turn_id is not None
                    and item.turn_id not in self._created_history_turn_ids
                ):
                    await self._store.ensure_turn(
                        turn_id=item.turn_id,
                        conversation_id=self.conversation_id,
                        binding_id=self.binding_id,
                        runtime_epoch=self.runtime_epoch,
                        historical=True,
                    )
                    self._created_history_turn_ids.add(item.turn_id)
        item.revision += 1
        self._apply_seq += 1
        result = await self._store.apply_item(
            SourceIdentity(
                self.binding_id,
                self.runtime_epoch,
                f"acp:{self._apply_seq}",
                IngestMode.HISTORICAL if self.historical else IngestMode.LIVE,
            ),
            ItemMutation(
                conversation_id=self.conversation_id,
                item_id=item.id,
                turn_id=item.turn_id,
                revision=item.revision,
                operation=ItemOperation.UPSERT,
                phase=item.phase,
                kind=item.kind,
                role=item.role,
                content=dict(item.content),
            ),
            source_name="acp",
            source_ref=item.source_ref,
            preview_text=str(item.content.get("text") or "")[:200] or None,
        )
        if result.status == "applied":
            self._existing_item_ids.add(item.id)

    async def finish_replay(self) -> None:
        if not self.historical:
            return
        await self._flush_message()
        await self._flush_turn_metadata()
        # Some agents omit user messages or tool updates during load. Resume
        # must still allocate fresh ids after everything CSM already owns.
        self._slot_index = max(self._slot_index, len(self._existing_item_ids))
        while self._stable_id("item", self._slot_index + 1) in self._existing_item_ids:
            self._slot_index += 1
        self._turn_index = max(self._turn_index, len(self._existing_turn_ids))
        while self._stable_id("turn", self._turn_index + 1) in self._existing_turn_ids:
            self._turn_index += 1
        self.historical = False
        self._active_message = None
        self._tools = {}
        self._plan = None
        self._cursor_plans = {}

    async def begin_prompt(self, text: str) -> str:
        if self.historical or self.external_session_id is None:
            raise RuntimeError("ACP session must finish bootstrap before prompting")
        if self._submitted_user:
            raise RuntimeError("ACP session already has an active prompt")
        await self._flush_message()
        await self._start_turn()
        user = self._next_item("message", "user")
        user.content = {"text": text}
        user.phase = ItemPhase.COMPLETE
        await self._persist(user)
        self._submitted_user = True
        assert self._turn_id is not None
        return self._turn_id

    async def finish_prompt(
        self,
        stop_reason: str,
        *,
        turn_usage: dict[str, Any] | None = None,
        raw_usage: dict[str, Any] | None = None,
    ) -> None:
        if not self._submitted_user or self._turn_id is None:
            raise RuntimeError("ACP session has no active prompt")
        target = {
            "end_turn": TurnState.COMPLETED,
            "cancelled": TurnState.CANCELLED,
            "refusal": TurnState.COMPLETED,
            "error": TurnState.FAILED,
        }.get(stop_reason, TurnState.INTERRUPTED)
        final_phase = {
            TurnState.COMPLETED: ItemPhase.COMPLETE,
            TurnState.CANCELLED: ItemPhase.CANCELLED,
            TurnState.FAILED: ItemPhase.FAILED,
            TurnState.INTERRUPTED: ItemPhase.INTERRUPTED,
        }[target]
        await self._flush_message(final_phase)
        for tool in self._tools.values():
            if tool.phase is ItemPhase.STREAMING:
                tool.phase = (
                    ItemPhase.CANCELLED if target is TurnState.CANCELLED
                    else ItemPhase.INTERRUPTED
                )
                await self._persist(tool)
        await self._store.finish_turn(
            self._turn_id,
            target,
            binding_id=self.binding_id,
            runtime_epoch=self.runtime_epoch,
            turn_usage=turn_usage,
            raw_usage=raw_usage,
        )
        self._submitted_user = False
        self._tools = {}
        self._plan = None
        self._cursor_plans = {}

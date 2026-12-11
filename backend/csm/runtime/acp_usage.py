"""Normalize optional ACP usage without conflating turn and session totals.

The end-turn token shape remains a draft; a malformed or absent extension must
not fail an otherwise completed chat turn. Session usage is context occupancy
plus optional cumulative cost, not a second token charge for the same turn.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


@dataclass(frozen=True, slots=True)
class AcpTurnUsage:
    total_tokens: int
    input_tokens: int
    output_tokens: int
    thought_tokens: int | None = None
    cached_read_tokens: int | None = None
    cached_write_tokens: int | None = None

    def as_dict(self) -> dict[str, int | None]:
        return {
            "total_tokens": self.total_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "thought_tokens": self.thought_tokens,
            "cached_read_tokens": self.cached_read_tokens,
            "cached_write_tokens": self.cached_write_tokens,
        }


@dataclass(frozen=True, slots=True)
class AcpSessionUsage:
    context_used: int
    context_size: int
    cumulative_cost_amount: float | None = None
    cumulative_cost_currency: str | None = None

    def as_dict(self) -> dict[str, int | float | str | None]:
        return {
            "context_used": self.context_used,
            "context_size": self.context_size,
            "cumulative_cost_amount": self.cumulative_cost_amount,
            "cumulative_cost_currency": self.cumulative_cost_currency,
        }


@dataclass(slots=True)
class AcpUsageTracker:
    """Latest session context/cost report for one ACP process."""

    latest: AcpSessionUsage | None = None

    def observe(
        self, method: str, params: dict[str, Any]
    ) -> AcpSessionUsage | None:
        if method != "session/update":
            return None
        parsed = parse_session_usage(params.get("update"))
        if parsed is not None:
            self.latest = parsed
        return parsed


def parse_turn_usage(value: Any) -> AcpTurnUsage | None:
    """Parse the optional prompt result; preserve unknown categories in raw RPC."""
    if not isinstance(value, dict):
        return None
    total = _count(value.get("totalTokens"))
    input_tokens = _count(value.get("inputTokens"))
    output_tokens = _count(value.get("outputTokens"))
    if total is None or input_tokens is None or output_tokens is None:
        return None
    optional: dict[str, int | None] = {}
    for source, target in (
        ("thoughtTokens", "thought_tokens"),
        ("cachedReadTokens", "cached_read_tokens"),
        ("cachedWriteTokens", "cached_write_tokens"),
    ):
        raw = value.get(source)
        parsed = _count(raw) if raw is not None else None
        if raw is not None and parsed is None:
            return None
        optional[target] = parsed
    return AcpTurnUsage(
        total_tokens=total,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        **optional,
    )


def parse_session_usage(update: Any) -> AcpSessionUsage | None:
    """Parse a `usage_update` without treating its context count as spend."""
    if not isinstance(update, dict) or update.get("sessionUpdate") != "usage_update":
        return None
    used = _count(update.get("used"))
    size = _count(update.get("size"))
    if used is None or size is None or size == 0:
        return None
    cost = update.get("cost")
    if cost is None:
        return AcpSessionUsage(context_used=used, context_size=size)
    if not isinstance(cost, dict):
        return None
    amount = cost.get("amount")
    currency = cost.get("currency")
    if (
        isinstance(amount, bool)
        or not isinstance(amount, (int, float))
        or not math.isfinite(amount)
        or amount < 0
        or not isinstance(currency, str)
        or len(currency) != 3
        or not currency.isalpha()
    ):
        return None
    return AcpSessionUsage(
        context_used=used,
        context_size=size,
        cumulative_cost_amount=float(amount),
        cumulative_cost_currency=currency.upper(),
    )

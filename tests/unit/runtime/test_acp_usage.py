from __future__ import annotations

from csm.runtime.acp_usage import parse_session_usage, parse_turn_usage


def test_turn_usage_keeps_reported_categories_without_recomputing_total() -> None:
    usage = parse_turn_usage({
        "totalTokens": 18,
        "inputTokens": 10,
        "outputTokens": 5,
        "thoughtTokens": 3,
        "cachedReadTokens": 4,
        "cachedWriteTokens": 1,
    })
    assert usage is not None
    assert usage.as_dict() == {
        "total_tokens": 18,
        "input_tokens": 10,
        "output_tokens": 5,
        "thought_tokens": 3,
        "cached_read_tokens": 4,
        "cached_write_tokens": 1,
    }


def test_optional_usage_is_ignored_when_missing_or_malformed() -> None:
    assert parse_turn_usage(None) is None
    assert parse_turn_usage({"totalTokens": 5, "inputTokens": True, "outputTokens": 2}) is None
    assert parse_turn_usage({"totalTokens": 5, "inputTokens": 3, "outputTokens": -1}) is None
    assert parse_session_usage({"sessionUpdate": "usage_update", "used": 8}) is None
    assert parse_session_usage({
        "sessionUpdate": "usage_update", "used": 8, "size": 100,
        "cost": {"amount": -0.1, "currency": "USD"},
    }) is None


def test_session_usage_is_context_and_cumulative_cost() -> None:
    usage = parse_session_usage({
        "sessionUpdate": "usage_update",
        "used": 1500,
        "size": 200000,
        "cost": {"amount": 0.012, "currency": "usd"},
    })
    assert usage is not None
    assert usage.as_dict() == {
        "context_used": 1500,
        "context_size": 200000,
        "cumulative_cost_amount": 0.012,
        "cumulative_cost_currency": "USD",
    }

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
from csm.api.tokens import _serialize_usage_live_snapshot, _usage_live_rows
from csm.models import UsageSnapshot
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


def _snapshot(**overrides):
    values = {
        "ts": datetime(2026, 9, 28, 9, 0),
        "agent": "codex",
        "session_pct": None,
        "session_reset": None,
        "week_pct": 42,
        "week_reset": "11:12 AM on 5 Oct",
        "tier": "ProLite",
        "subscription_type": "ProLite",
        "source": "scheduled",
        "duration_ms": 1500,
        "error": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_failed_attempt_keeps_last_successful_usage_visible():
    success = _snapshot()
    failed = _snapshot(
        ts=datetime(2026, 9, 28, 9, 30),
        week_pct=None,
        week_reset=None,
        tier=None,
        subscription_type=None,
        duration_ms=40000,
        error="parse missed weekly limit",
    )

    payload = _serialize_usage_live_snapshot(failed, success)

    assert payload["week_pct"] == 42
    assert payload["ts"] == "2026-09-28T09:00:00+00:00"
    assert payload["error"] == "parse missed weekly limit"
    assert payload["probe_ts"] == "2026-09-28T09:30:00+00:00"
    assert payload["duration_ms"] == 40000


def test_successful_attempt_is_returned_without_overlay():
    success = _snapshot()
    payload = _serialize_usage_live_snapshot(success, None)
    assert payload["week_pct"] == 42
    assert payload["error"] is None
    assert payload["probe_ts"] == payload["ts"]


@pytest.mark.asyncio
async def test_usage_query_finds_success_before_latest_failure():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(UsageSnapshot.__table__.create)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sm() as db:
            db.add_all([
                UsageSnapshot(
                    ts=datetime(2026, 9, 28, 9, 0),
                    agent="codex",
                    week_pct=42,
                    error=None,
                ),
                UsageSnapshot(
                    ts=datetime(2026, 9, 28, 9, 30),
                    agent="codex",
                    week_pct=None,
                    error="probe failed",
                ),
            ])
            await db.commit()
            latest, success = await _usage_live_rows(db, "codex")
            assert latest.error == "probe failed"
            assert success.week_pct == 42
    finally:
        await engine.dispose()

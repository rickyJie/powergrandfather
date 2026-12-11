"""Unit tests for the codex /status pane parser.

Independent of pexpect / real subprocess — feeds captured pane strings to
`_parse_pane` and asserts the five extracted values (session_pct_used,
session_reset, week_pct_used, week_reset, tier).
"""
from __future__ import annotations

from datetime import datetime

import pytest
from csm.modules.token.codex_usage_probe import (
    CodexUsagePoller,
    CodexUsageProbeResult,
    _parse_pane,
    _parse_rate_limit_response,
)

# Real /status pane captured from codex 0.145.0 on 2026-09-15, with the
# percentages and reset strings verbatim.
#
# THREE limit lines, which is the whole reason this fixture was recaptured.
# `gpt-reserve Weekly limit` is an unrelated reserve pool that happens to
# carry the same words; it sits at 100% left because nothing spends it. A
# pattern anchored on `Weekly limit` matches it FIRST, so the weekly reading
# was a permanent 0% used and the reset string belonged to the wrong pool —
# that is the "codex usage is always 0" report. The `5h limit` line is new
# too; the parser had none, and the UI hid the row on the strength of a
# comment saying codex has no such window.
_REAL_STATUS_PANE = """
/status

╭──────────────────────────────────────────────────────────────────────────────────────────╮
│  >_ OpenAI Codex (v0.145.0)                                                              │
│                                                                                          │
│ Visit https://chatgpt.com/codex/settings/usage for up-to-date                            │
│ information on rate limits and credits                                                   │
│                                                                                          │
│  Model:                      gpt-5.6-sol (reasoning low, summaries auto)                 │
│  Directory:                  /tmp                                                        │
│  Permissions:                Full Access                                                 │
│  Account:                    owner@example.com (Plus)                                    │
│  Session:                    019f9d0d-2835-7d42-a1eb-83fb57b88952                        │
│                                                                                          │
│  gpt-reserve Weekly limit:   [████████████████████] 100% left (resets 11:33 on 22 Sep)   │
│  5h limit:                   [████████████████████] 100% left (resets 16:33)             │
│  Weekly limit:               [██████████████████░░] 89% left (resets 06:07 on 20 Sep)    │
╰──────────────────────────────────────────────────────────────────────────────────────────╯
"""


def test_parse_pane_real_capture():
    session_pct, session_reset, week_pct, week_reset, tier = _parse_pane(
        _REAL_STATUS_PANE
    )
    # 89% left → 11% used. Cross-checked against the same session's rollout
    # jsonl, whose `rate_limits.secondary.used_percent` reads 11.0.
    assert week_pct == 11
    assert week_reset == "06:07 on 20 Sep"
    assert session_pct == 0
    assert session_reset == "16:33"
    assert tier == "Plus"


def test_reserve_pool_is_not_the_weekly_limit():
    """The decoy on its own: a reserve line must never answer for weekly.

    Ordering is the trap — the reserve pool renders ABOVE the real limit, so
    a first-match parser reads the one that is always full.
    """
    pane = (
        "  gpt-reserve Weekly limit:   [████] 100% left (resets 11:33 on 22 Sep)\n"
        "  Weekly limit:               [██░░] 40% left (resets 06:07 on 20 Sep)\n"
    )
    _, _, week_pct, week_reset, _ = _parse_pane(pane)
    assert week_pct == 60
    assert week_reset == "06:07 on 20 Sep"


def test_a_reserve_5h_pool_would_be_skipped_too():
    """Same rule, applied to a line codex does not render yet.

    The guard is "a label owns its line", not a list of known decoys.
    """
    pane = (
        "  gpt-reserve 5h limit:   [████] 100% left (resets 09:00)\n"
        "  5h limit:               [█░░░] 25% left (resets 16:33)\n"
    )
    session_pct, session_reset, _, _, _ = _parse_pane(pane)
    assert session_pct == 75
    assert session_reset == "16:33"


def test_last_render_of_the_panel_wins():
    """A TUI repaints, so an accumulated pane holds several copies of it.

    The earliest is the one most likely to predate the server-side refresh.
    """
    pane = (
        "  Weekly limit: [████] 100% left (resets 06:07 on 20 Sep)\n"
        "  Weekly limit: [██░░] 89% left (resets 06:07 on 20 Sep)\n"
    )
    _, _, week_pct, _, _ = _parse_pane(pane)
    assert week_pct == 11


def test_parse_pane_partial_used():
    pane = "Weekly limit: [████░░░░░░░░░░░░] 40% left (resets 09:00 on 12 Sep)"
    _, _, week_pct, week_reset, tier = _parse_pane(pane)
    assert week_pct == 60  # 100 - 40
    assert week_reset == "09:00 on 12 Sep"
    assert tier is None  # no Account line in this fixture


def test_percent_used_is_taken_as_used():
    """Polarity comes from the word, not from an assumption about it."""
    pane = "Weekly limit: [████░░░░] 40% used (resets 09:00 on 12 Sep)"
    _, _, week_pct, _, _ = _parse_pane(pane)
    assert week_pct == 40


def test_parse_pane_zero_pct_left():
    """When quota is fully spent, codex renders 0% left."""
    pane = "Weekly limit: [░░░░░░░░░░░░░░░░░░░░] 0% left (resets 14:00 on 5 Aug)"
    _, _, week_pct, _, _ = _parse_pane(pane)
    assert week_pct == 100


def test_parse_pane_over_100_clamps():
    """Codex has been seen to render 101% during a refresh — clamp to 100."""
    pane = "Weekly limit: [X] 101% left (resets 12:00 on 1 Sep)"
    _, _, week_pct, _, _ = _parse_pane(pane)
    assert week_pct == 0  # 101 clamped to 100, then 100-100=0


def test_parse_pane_missing_reset_still_gets_pct():
    """Reset clause missing shouldn't kill the pct parse."""
    pane = "Weekly limit: [████] 75% left"
    _, _, week_pct, week_reset, _ = _parse_pane(pane)
    assert week_pct == 25
    assert week_reset is None


def test_reset_may_wrap_to_the_next_line():
    """Narrow terminals push `(resets …)` onto its own line."""
    pane = (
        "  Weekly limit:  [████████████████████] 62% left\n"
        "                 (resets 14:11 on 2 Aug)\n"
    )
    _, _, week_pct, week_reset, _ = _parse_pane(pane)
    assert week_pct == 38
    assert week_reset == "14:11 on 2 Aug"


def test_parse_pane_missing_weekly_line():
    """Reset text present elsewhere shouldn't be misattributed to weekly."""
    pane = (
        " Account:  x@y.com (Pro)\n"
        " resets any time you talk to support\n"
    )
    _, _, week_pct, week_reset, tier = _parse_pane(pane)
    assert week_pct is None
    assert week_reset is None
    assert tier == "Pro"


def test_an_older_codex_with_no_5h_window_still_parses():
    """The 5h line is new; its absence must not cost the weekly reading."""
    pane = (
        " Account:  user@x.com (Plus)\n"
        " Weekly limit: [████] 55% left (resets 08:00 on 3 Aug)\n"
    )
    session_pct, session_reset, week_pct, _, _ = _parse_pane(pane)
    assert (session_pct, session_reset) == (None, None)
    assert week_pct == 45


def test_parse_pane_tier_variants():
    """Codex tier names include Plus / Pro / Team / Enterprise."""
    for name in ("Plus", "Pro", "Team", "Enterprise"):
        pane = f"Account:  user@x.com ({name})\nWeekly limit: [] 50% left (resets tomorrow)"
        *_, tier = _parse_pane(pane)
        assert tier == name, f"expected {name} but got {tier}"


def test_parse_pane_case_insensitive_labels():
    pane = (
        "account:  user@example.com (Plus)\n"
        "weekly limit: [] 30% left (resets 08:00 on 3 Aug)\n"
        "5H LIMIT: [] 20% left (resets 16:33)\n"
    )
    session_pct, _, week_pct, week_reset, tier = _parse_pane(pane)
    assert week_pct == 70
    assert session_pct == 80
    assert week_reset == "08:00 on 3 Aug"
    assert tier == "Plus"


def test_parse_pane_empty_returns_all_none():
    assert _parse_pane("some unrelated text") == (None, None, None, None, None)


def test_parse_pane_refresh_marker_returns_none():
    """First /status call: 'Limits: refresh requested; run /status again shortly.'
    Parser should return no percentages so the caller can detect the
    refresh-not-ready case."""
    pane = (
        " Account:  user@x.com (Plus)\n"
        " Limits:   refresh requested; run /status again shortly.\n"
    )
    session_pct, _, week_pct, week_reset, tier = _parse_pane(pane)
    assert session_pct is None
    assert week_pct is None
    assert week_reset is None
    assert tier == "Plus"


def test_parse_pane_codex_0157_cursor_render_capture():
    """0.157 paints rows with cursor moves, so ANSI stripping joins them."""
    pane = (
        "menu noise/status╭──╮│  Account:  ProLite  ││  "
        "Weekly limit: [████░░]59%left (resets 11:12 AM on 5 Oct) ││  "
        "Luna Reserve Weekly limit: [████]98%left "
        "(resets 5:16 PM on 3 Oct) │╰──╯"
    )
    session_pct, _, week_pct, week_reset, tier = _parse_pane(pane)
    assert session_pct is None
    assert week_pct == 41
    assert week_reset == "11:12 AM on 5 Oct"
    assert tier == "ProLite"


def test_structured_rate_limits_choose_codex_not_reserve():
    payload = {
        "rateLimits": {
            "planType": "prolite",
            "primary": {
                "usedPercent": 42,
                "windowDurationMins": 10080,
                "resetsAt": 1791169967,
            },
            "secondary": None,
        },
        "rateLimitsByLimitId": {
            "base_model_inference": {
                "limitName": "gpt-reserve",
                "planType": "prolite",
                "primary": {
                    "usedPercent": 2,
                    "windowDurationMins": 10080,
                    "resetsAt": 1791019012,
                },
            },
            "codex": {
                "planType": "prolite",
                "primary": {
                    "usedPercent": 42,
                    "windowDurationMins": 10080,
                    "resetsAt": 1791169967,
                },
                "secondary": None,
            },
        },
    }
    session_pct, session_reset, week_pct, week_reset, tier = (
        _parse_rate_limit_response(payload)
    )
    assert (session_pct, session_reset) == (None, None)
    assert week_pct == 42
    assert "5 Oct" in week_reset
    assert tier == "ProLite"


def test_structured_rate_limits_classify_windows_by_duration():
    payload = {
        "rateLimits": {
            "planType": "pro",
            "primary": {
                "usedPercent": 20,
                "windowDurationMins": 300,
                "resetsAt": 1790593200,
            },
            "secondary": {
                "usedPercent": 35,
                "windowDurationMins": 10080,
                "resetsAt": 1791169967,
            },
        }
    }
    session_pct, session_reset, week_pct, week_reset, tier = (
        _parse_rate_limit_response(payload)
    )
    assert session_pct == 20
    assert session_reset
    assert week_pct == 35
    assert week_reset
    assert tier == "Pro"


def _probe_result(*, week_pct=None, error=None):
    return CodexUsageProbeResult(
        session_pct=None,
        session_reset=None,
        week_pct=week_pct,
        week_reset="tomorrow" if week_pct is not None else None,
        tier="Pro" if week_pct is not None else None,
        subscription_type="Pro" if week_pct is not None else None,
        raw_pane="",
        error=error,
        duration_ms=1,
        fetched_at=datetime(2026, 9, 28),
    )


@pytest.mark.asyncio
async def test_poller_prefers_structured_probe(monkeypatch, tmp_path):
    poller = CodexUsagePoller(cwd=str(tmp_path))

    async def structured():
        return _probe_result(week_pct=42)

    def legacy():
        raise AssertionError("legacy probe should not run")

    monkeypatch.setattr(poller, "_probe_app_server", structured)
    monkeypatch.setattr(poller, "_probe_sync", legacy)
    result = await poller.probe()
    assert result.week_pct == 42


@pytest.mark.asyncio
async def test_poller_falls_back_for_older_codex(monkeypatch, tmp_path):
    poller = CodexUsagePoller(cwd=str(tmp_path))

    async def structured():
        return _probe_result(error="method not found")

    monkeypatch.setattr(poller, "_probe_app_server", structured)
    monkeypatch.setattr(poller, "_probe_sync", lambda: _probe_result(week_pct=17))
    result = await poller.probe()
    assert result.week_pct == 17
    assert result.error is None

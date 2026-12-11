"""Unit tests for the claude /usage pane parser.

Independent of pexpect / real subprocess — feeds captured pane strings to
`_parse_pane` and asserts the four extracted values (session_pct,
session_reset, week_pct, week_reset).
"""
from __future__ import annotations

from csm.modules.token.usage_polling import _parse_pane

# Real pane captured from claude 2.1.233 on 2026-09-17, ANSI already
# stripped by `_strip_ansi` — i.e. exactly what the parser is handed.
#
# Note the damage, and that it is NOT noise added for the test: ink repaints
# differentially, skipping columns that are already correct with `ESC[<n>C`,
# and stripping that escape deletes the column. So the session block's label
# arrives as "Rests", and the surrounding prose loses letters too ("remved",
# "othr devices", "sessins"). The week block's label survived on this run;
# the session one had not survived on any run for three days.
_REAL_PANE = """
  Total cost:         $0.0000
Total duration (API):  0s
  Total duration(wall):6s
Total code changes:    0 lines added, 0 lines remved
  Usag:   0input,0 output, 0 cache read, 0cachewrite

  Current session
██████████                                         20% used
  Rests 10pm (Asia/Shanghai)

  Current week (all models)
██████████████████████                             44% used
  Resets Sep 20,12am(Asia/Shanghai)

  What's contributing to your limits usage?
Approximate, based on local sessions on this machine — does not include othr devices or claude.ai

  Scanning local sessins…

  Refreshing…

  Esc to cancel
"""

# ...and the separator the probe ACTUALLY hands over. ink repaints by moving
# the cursor with a bare `\r`; it does not emit `\n`, so the real pane is one
# single line as far as `re` is concerned (`re.M` treats only `\n` as a line
# boundary — `\r` is plain whitespace to it). A fixture written with `\n` is
# therefore easier to read and unable to fail: the first version of this file
# passed on it while the live probe returned None for both reset strings.
# Every assertion below runs against BOTH forms.
_REAL_PANE_CR = _REAL_PANE.replace("\n", "\r")


def _both(pane: str) -> list[tuple]:
    """Parse a pane both ways. The two results must always agree."""
    return [_parse_pane(pane), _parse_pane(pane.replace("\n", "\r"))]


def test_parse_pane_real_capture():
    """The whole point: a label with a letter missing still yields a time."""
    for parsed in (_parse_pane(_REAL_PANE), _parse_pane(_REAL_PANE_CR)):
        session_pct, session_reset, week_pct, week_reset = parsed
        assert session_pct == 20
        assert session_reset == "10pm (Asia/Shanghai)"
        assert week_pct == 44
        assert week_reset == "Sep 20,12am(Asia/Shanghai)"


def test_parse_pane_intact_labels():
    """An undamaged pane — the case that worked all along, kept as control."""
    pane = (
        "  Current session\n"
        "████        19% used\n"
        "  Resets 5:40pm (Asia/Shanghai)\n"
        "\n"
        "  Current week (all models)\n"
        "██          7% used\n"
        "  Resets Sep 20,12am(Asia/Shanghai)\n"
    )
    assert _both(pane) == [(19, "5:40pm (Asia/Shanghai)", 7, "Sep 20,12am(Asia/Shanghai)")] * 2


def test_parse_pane_other_label_damage():
    """Every interior letter is droppable, so none of them may be required."""
    for label in ("Rese", "Reses", "Reset", "Rests", "Rests", "Rsets"):
        pane = (
            "  Current session\n"
            "████        19% used\n"
            f"  {label} 5:40pm (Asia/Shanghai)\n"
            "  Current week\n"
            "██          7% used\n"
            f"  {label} Sep 20,12am\n"
        )
        assert [p[1] for p in _both(pane)] == ["5:40pm (Asia/Shanghai)"] * 2, label


def test_parse_pane_reset_line_missing_keeps_pct():
    """A dropped reset line must not take the percentage down with it."""
    pane = (
        "  Current session\n"
        "████        19% used\n"
        "\n"
        "  Current week (all models)\n"
        "██          7% used\n"
        "  Resets Sep 20,12am\n"
    )
    assert _both(pane) == [(19, None, 7, "Sep 20,12am")] * 2


def test_parse_pane_prose_is_not_a_reset_line():
    """The week block runs to the end of the pane, tips and all.

    Without an anchor, any capitalised word followed by text reads as a
    reset value — and the week block is where the CLI prints its usage
    advice. `Refreshing…` has no value after it; `Reduce` does.
    """
    pane = (
        "  Current session\n"
        "████        19% used\n"
        "  Resets 5:40pm\n"
        "  Current week (all models)\n"
        "██          7% used\n"
        "  Resets Sep 20,12am\n"
        "  Refreshing…\n"
        "  Reduce your usage by running /compact mid-task\n"
    )
    assert [p[3] for p in _both(pane)] == ["Sep 20,12am"] * 2


def test_parse_pane_no_bar_yields_nothing():
    """A pane scraped before the fetch resolved has prose but no numbers.

    The week block extends to the end of the pane, so reset-looking text
    down there would otherwise be attributed to a bar that never rendered.
    """
    pane = (
        "  Current session\n"
        "  Loading…\n"
        "  Current week (all models)\n"
        "  Loading…\n"
        "  Resets Sep 20,12am\n"
    )
    assert _both(pane) == [(None, None, None, None)] * 2


def test_parse_pane_unsplittable():
    pane = "nothing here that looks like a usage panel"
    assert _both(pane) == [(None, None, None, None)] * 2

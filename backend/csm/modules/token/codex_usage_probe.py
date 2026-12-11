"""Codex rate-limit probe — parallel to `usage_polling.py` for claude.

The primary source is the structured ``account/rateLimits/read`` app-server
RPC.  The TUI ``/status`` scraper remains as a compatibility fallback for
older Codex releases that do not expose that method.

Codex's TUI `/status` slash-command opens a status panel that includes
the current subscription's rate-limit window. Rendered pane looks like:

    ╭──────────────────────────────────────────────────────────────╮
    │  >_ OpenAI Codex (v0.145.0)                                  │
    │                                                              │
    │ Visit https://chatgpt.com/codex/settings/usage for up-to-date│
    │ information on rate limits and credits                       │
    │                                                              │
    │  Model:                gpt-5.6-sol (reasoning low, ...)      │
    │  Directory:            /tmp                                  │
    │  Permissions:          Full Access                           │
    │  Agents.md:            <none>                                │
    │  Account:              user@example.com (Plus)               │
    │  Collaboration mode:   Default                               │
    │  Session:              019f...                               │
    │                                                              │
    │  gpt-reserve Weekly limit: [████████████████████] 100% left   │
    │  5h limit:                 [████████████████████] 100% left   │
    │                            (resets 16:33)                     │
    │  Weekly limit:             [██████████████████░░] 89% left     │
    │                            (resets 06:07 on 20 Sep)           │
    ╰──────────────────────────────────────────────────────────────╯

# Three limit lines, and only one of them is the weekly limit

Codex 0.145.0 renders a 5h window as well as a weekly one, and above
both an unrelated **gpt-reserve** pool that happens to be labelled
`Weekly limit` too. A pattern anchored on the words "Weekly limit"
matches that reserve line FIRST, and the reserve pool is untouched — so the
weekly reading was `100% left` → `0% used`, permanently, and its
`resets` string was the reserve pool's. That was the "codex usage is
always 0" report, together with a 5h window nothing was looking for.

So a label must own its LINE: nothing but border and whitespace may
precede it. `gpt-reserve Weekly limit` fails that and is skipped, which
is also what would happen to a future `gpt-reserve 5h limit`.

# /status protocol quirk

First `/status` call returns:
    Limits: refresh requested; run /status again shortly.

The real numbers only appear on the SECOND call after codex has fetched
fresh data server-side. Probe sends `/status` twice with a wait between.

# Field mapping (aligned with claude for shared UI rendering)

- `session_pct` / `session_reset` — the 5h window, same meaning as
  claude's. Was hardcoded None back when codex had no such window.
- `week_pct` — **used** percentage (converted from codex's "N% left" so
  a lower number means less-consumed in both agents' rows)
- `week_reset` — raw display string, e.g. `"14:11 on 2 Aug"`. Year is
  omitted by codex; we keep the raw so the UI shows exactly what codex
  showed. No parse into ISO — same as claude.
- `tier` / `subscription_type` — both hold the tier name from the
  Account line, e.g. `"Plus"` / `"Pro"` / `"Team"` / `"Enterprise"`.
  Duplicated to match claude's split; UI reads whichever it uses.

# Failure modes handled

- codex binary missing → `error='codex binary not on PATH'`
- pexpect timeout → `error='pexpect: TIMEOUT: ...'`
- `/status` pane never renders → `week_pct=None`, `error='parse missed weekly limit'`
- refresh never completes (both /status calls still say "refresh requested")
  → still tries to parse, records `error='refresh not ready'`

# Concurrency

Serialised inside the poller via an asyncio.Lock. Wrapped by
`UsageScheduler` which uses `asyncio.gather` per-tick (claude + codex).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pexpect

from csm.utils.time import now_utc_naive

log = logging.getLogger(__name__)


@dataclass
class CodexUsageProbeResult:
    """Parsed codex /status panel snapshot. All fields may be None.

    Shape mirrors claude's `UsageProbeResult` so the API + frontend can
    render both from the same code path.
    """
    session_pct: int | None       # 0-100, used% of the 5h window
    session_reset: str | None     # raw string, e.g. "16:33"
    week_pct: int | None          # 0-100, used% (converted from "N% left")
    week_reset: str | None        # raw string, e.g. "14:11 on 2 Aug"
    tier: str | None              # "Plus" / "Pro" / "Team" / ...
    subscription_type: str | None # same as tier — duplicated for claude parity
    raw_pane: str
    error: str | None
    duration_ms: int
    fetched_at: datetime

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d['fetched_at'] = self.fetched_at.isoformat()
        return d

    @property
    def ok(self) -> bool:
        return self.session_pct is not None or self.week_pct is not None


_ANSI = re.compile(r'\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b\(B|\x1b\\')
_CTRL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')


def _strip_ansi(s: str) -> str:
    return _CTRL.sub('', _ANSI.sub('', s))


# A limit label owns its line: `[^A-Za-z0-9]*` can cross the box border and
# whitespace but NOT the word `gpt-reserve`, which is the whole point.
_WEEK_LABEL_RE = re.compile(r'^[^A-Za-z0-9]*Weekly\s+limit\s*:', re.IGNORECASE)
_SESSION_LABEL_RE = re.compile(r'^[^A-Za-z0-9]*5\s*h\s+limit\s*:', re.IGNORECASE)
# "89% left" / "11% used" — the word decides the polarity rather than an
# assumption about it, since only one of the two can be right.
_PCT_RE = re.compile(r'(\d{1,3})\s*%\s*(left|used|remaining)', re.IGNORECASE)
# The reset clause rides on the label's line at wide terminal widths and wraps
# to the next one when narrow, so both are searched.
_RESET_RE = re.compile(r'resets?\s+([^)\n]+?)(?:\)|\r|\n|$)', re.IGNORECASE)
# How many lines after the label a wrapped `(resets …)` may appear on.
_RESET_LOOKAHEAD = 2
# How long to keep reading for the /status panel to appear after the second
# request. Generous: the cost of waiting is seconds on a 30-minute schedule,
# the cost of giving up early is a blank snapshot that outranks a good one.
_RENDER_WAIT_SEC = 20.0
# Account: <email> (Tier)  — tier is the parenthesised token at line-end.
_ACCOUNT_TIER_RE = re.compile(
    r'Account\s*:\s*\S[^\n]*?\(([A-Za-z][A-Za-z0-9 +]*?)\)',
    re.IGNORECASE,
)
_ACCOUNT_BARE_TIER_RE = re.compile(
    r'^[^A-Za-z0-9]*Account\s*:\s*([A-Za-z][A-Za-z0-9 +_-]*?)\s*$',
    re.IGNORECASE,
)


def _used_pct(line: str) -> int | None:
    """The USED percentage on a limit line, whichever way it is phrased."""
    m = _PCT_RE.search(line)
    if not m:
        return None
    # Clamp: codex has occasionally rendered 101% during refresh.
    value = max(0, min(100, int(m.group(1))))
    return value if m.group(2).lower() == 'used' else 100 - value


def _reset_from(lines: list[str], i: int) -> str | None:
    for line in lines[i:i + 1 + _RESET_LOOKAHEAD]:
        m = _RESET_RE.search(line)
        if m:
            return m.group(1).strip()
    return None


def _parse_pane(
    pane: str,
) -> tuple[int | None, str | None, int | None, str | None, str | None]:
    """Extract (session_pct, session_reset, week_pct, week_reset, tier).

    Percentages are USED, for both windows and both agents.

    Each field is optional — one missing / renamed line doesn't fail the
    whole parse, matching claude's parser philosophy.

    The LAST match for a label wins. A TUI repaints its whole panel, so an
    accumulated pane holds several renders of it, and the earliest of them is
    the one most likely to still say "refresh requested".
    """
    session_pct: int | None = None
    session_reset: str | None = None
    week_pct: int | None = None
    week_reset: str | None = None

    # Codex 0.157 switched to cursor-positioned repainting.  Removing ANSI
    # escape sequences from that output joins every visual row into one long
    # physical line, but each row still has a box-border `│`.  Treat that
    # border as a logical newline while retaining support for older captures.
    lines = pane.replace('│', '\n').splitlines()
    for i, line in enumerate(lines):
        if _WEEK_LABEL_RE.match(line):
            pct = _used_pct(line)
            if pct is not None:
                week_pct = pct
                week_reset = _reset_from(lines, i)
        elif _SESSION_LABEL_RE.match(line):
            pct = _used_pct(line)
            if pct is not None:
                session_pct = pct
                session_reset = _reset_from(lines, i)

    tier: str | None = None
    for line in lines:
        tm = _ACCOUNT_TIER_RE.search(line)
        if tm:
            tier = tm.group(1).strip()
            continue
        tm = _ACCOUNT_BARE_TIER_RE.match(line)
        if tm:
            tier = tm.group(1).strip()

    return session_pct, session_reset, week_pct, week_reset, tier


def _field(value: Any, camel: str, snake: str) -> Any:
    if not isinstance(value, dict):
        return None
    return value.get(camel, value.get(snake))


def _display_plan_type(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    words = re.split(r'[_-]+', value.strip())
    return ' '.join('ProLite' if word.lower() == 'prolite' else word.title() for word in words)


def _display_reset(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        local = datetime.fromtimestamp(float(value)).astimezone()
    except (OSError, OverflowError, TypeError, ValueError):
        return None
    hour = local.hour % 12 or 12
    return f'{hour}:{local.minute:02d} {local:%p} on {local.day} {local:%b}'


def _parse_rate_limit_response(
    payload: dict[str, Any],
) -> tuple[int | None, str | None, int | None, str | None, str | None]:
    """Parse the structured app-server quota response.

    Prefer the named ``codex`` pool so reserve/model pools cannot masquerade
    as the plan quota.  Both app-server camelCase and rollout snake_case are
    accepted to keep the parser reusable across Codex versions.
    """
    by_id = _field(payload, 'rateLimitsByLimitId', 'rate_limits_by_limit_id')
    limits: Any = by_id.get('codex') if isinstance(by_id, dict) else None
    if not isinstance(limits, dict):
        limits = _field(payload, 'rateLimits', 'rate_limits')
    if not isinstance(limits, dict):
        return None, None, None, None, None

    session_pct: int | None = None
    session_reset: str | None = None
    week_pct: int | None = None
    week_reset: str | None = None

    for name in ('primary', 'secondary'):
        window = limits.get(name)
        if not isinstance(window, dict):
            continue
        used = _field(window, 'usedPercent', 'used_percent')
        duration = _field(window, 'windowDurationMins', 'window_minutes')
        try:
            pct = max(0, min(100, int(round(float(used)))))
            minutes = int(duration)
        except (TypeError, ValueError):
            continue
        reset = _display_reset(_field(window, 'resetsAt', 'resets_at'))
        if minutes <= 24 * 60:
            session_pct, session_reset = pct, reset
        else:
            week_pct, week_reset = pct, reset

    tier = _display_plan_type(_field(limits, 'planType', 'plan_type'))
    return session_pct, session_reset, week_pct, week_reset, tier


async def _write_rpc(
    writer: asyncio.StreamWriter,
    message: dict[str, Any],
) -> None:
    writer.write(json.dumps(message, separators=(',', ':')).encode() + b'\n')
    await writer.drain()


async def _read_rpc_response(
    reader: asyncio.StreamReader,
    request_id: int,
) -> dict[str, Any]:
    """Read JSONL until the requested response, ignoring notifications."""
    while line := await reader.readline():
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict) or message.get('id') != request_id:
            continue
        if message.get('error') is not None:
            raise RuntimeError(f"app-server RPC error: {message['error']}")
        result = message.get('result')
        if not isinstance(result, dict):
            raise RuntimeError('app-server RPC returned no object result')
        return result
    raise RuntimeError('app-server closed before returning rate limits')


class CodexUsagePoller:
    """Read structured app-server limits, with TUI scraping as fallback."""

    def __init__(
        self,
        codex_cmd: str = 'codex --dangerously-bypass-approvals-and-sandbox -c mcp_servers={}',
        timeout_sec: int = 60,
        cwd: str | None = None,
        app_server_cmd: tuple[str, ...] = ('codex', 'app-server', '--stdio'),
        app_server_timeout_sec: float = 10.0,
    ):
        self._cmd = codex_cmd
        self._timeout = timeout_sec
        self._app_server_cmd = app_server_cmd
        self._app_server_timeout = app_server_timeout_sec
        # Stable trusted dir under $HOME so a reboot / /tmp cleanup doesn't
        # re-trigger the trust prompt on every probe.
        self._cwd = cwd or str(Path.home() / '.csm' / 'codex_status_probe')
        self._lock = asyncio.Lock()

    async def probe(self) -> CodexUsageProbeResult:
        async with self._lock:
            structured = await self._probe_app_server()
            if structured.ok:
                return structured

            legacy = await asyncio.to_thread(self._probe_sync)
            if legacy.ok:
                log.warning(
                    "codex app-server usage probe failed; using /status fallback: %s",
                    structured.error,
                )
                return legacy

            errors = [
                f'app-server: {structured.error}' if structured.error else None,
                f'/status: {legacy.error}' if legacy.error else None,
            ]
            legacy.error = '; '.join(error for error in errors if error)[:400] or None
            return legacy

    async def _probe_app_server(self) -> CodexUsageProbeResult:
        start = time.monotonic()
        Path(self._cwd).mkdir(parents=True, exist_ok=True)
        process: asyncio.subprocess.Process | None = None
        stderr_task: asyncio.Task[bytes] | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                *self._app_server_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._cwd,
            )
            assert process.stdin is not None
            assert process.stdout is not None
            assert process.stderr is not None
            stderr_task = asyncio.create_task(process.stderr.read())

            async def _request() -> dict[str, Any]:
                await _write_rpc(
                    process.stdin,
                    {
                        'id': 1,
                        'method': 'initialize',
                        'params': {
                            'clientInfo': {
                                'name': 'csm-usage-probe',
                                'version': '1',
                            },
                            'capabilities': {'experimentalApi': True},
                        },
                    },
                )
                await _read_rpc_response(process.stdout, 1)
                await _write_rpc(process.stdin, {'method': 'initialized'})
                await _write_rpc(
                    process.stdin,
                    {
                        'id': 2,
                        'method': 'account/rateLimits/read',
                        'params': {
                            'excludeResetCreditDetails': True,
                            'supportsLunaReserve': False,
                        },
                    },
                )
                return await _read_rpc_response(process.stdout, 2)

            payload = await asyncio.wait_for(
                _request(), timeout=self._app_server_timeout,
            )
            session_pct, session_reset, week_pct, week_reset, tier = (
                _parse_rate_limit_response(payload)
            )
            if session_pct is None and week_pct is None:
                return _error_result(start, 'structured response had no plan limits')
            return CodexUsageProbeResult(
                session_pct=session_pct,
                session_reset=session_reset,
                week_pct=week_pct,
                week_reset=week_reset,
                tier=tier,
                subscription_type=tier,
                raw_pane='',
                error=None,
                duration_ms=int((time.monotonic() - start) * 1000),
                fetched_at=now_utc_naive(),
            )
        except FileNotFoundError:
            return _error_result(start, 'codex binary not on PATH')
        except TimeoutError:
            return _error_result(start, 'app-server rate-limit request timed out')
        except (OSError, RuntimeError, ValueError) as exc:
            return _error_result(start, f'{exc.__class__.__name__}: {exc}')
        finally:
            if process is not None:
                if process.stdin is not None:
                    process.stdin.close()
                    with suppress(BrokenPipeError, ConnectionResetError):
                        await process.stdin.wait_closed()
                if process.returncode is None:
                    try:
                        await asyncio.wait_for(process.wait(), timeout=1.0)
                    except TimeoutError:
                        process.terminate()
                        with suppress(TimeoutError):
                            await asyncio.wait_for(process.wait(), timeout=1.0)
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            if stderr_task is not None:
                if not stderr_task.done():
                    stderr_task.cancel()
                with suppress(asyncio.CancelledError):
                    await stderr_task

    def _probe_sync(self) -> CodexUsageProbeResult:
        start = time.monotonic()
        Path(self._cwd).mkdir(parents=True, exist_ok=True)
        child: pexpect.spawn | None = None
        try:
            child = pexpect.spawn(
                self._cmd,
                encoding='utf-8',
                timeout=self._timeout,
                dimensions=(60, 200),
                cwd=self._cwd,
            )
            # Wait for TUI to fully boot (MCP + welcome screen).
            time.sleep(8)
            _drain(child, timeout=1.0)

            # First /status — usually returns "refresh requested".
            _send_cmd(child, '/status')
            time.sleep(3)
            _drain(child, timeout=1.0)

            # Give the server-side refresh a beat to complete.
            time.sleep(5)

            # Second /status — has the real limit lines.
            #
            # Read until the panel is THERE rather than for a fixed four
            # seconds. One run in a handful used to come back with a pane that
            # had no Account line and no limits at all — the panel simply had
            # not rendered yet — and that empty result then replaced a good
            # snapshot for the next half hour, because `/usage-live` serves the
            # latest row whatever it says. Accumulating across drains matters
            # as much as the waiting: a single `_drain` keeps only what it read.
            _send_cmd(child, '/status')
            pane = ''
            clean = ''
            parsed: tuple[int | None, str | None, int | None, str | None, str | None] = (
                None, None, None, None, None,
            )
            deadline = time.monotonic() + _RENDER_WAIT_SEC
            while time.monotonic() < deadline:
                pane += _drain(child, timeout=1.0)
                clean = _strip_ansi(pane)
                parsed = _parse_pane(clean)
                if parsed[2] is not None:   # week_pct — the load-bearing one
                    break

            session_pct, session_reset, week_pct, week_reset, tier = parsed
            elapsed = int((time.monotonic() - start) * 1000)

            err: str | None = None
            if week_pct is None:
                # If codex still says "refresh requested" both times, be
                # explicit about why we got nothing.
                if 'refresh requested' in clean.lower():
                    err = 'refresh not ready'
                else:
                    err = 'parse missed weekly limit'
            elif session_pct is None:
                # LOGGED, not recorded as an error: `UsageSnapshot.error` is
                # what the UI paints red and treats as "this row is unusable",
                # and a codex old enough to have no 5h line still gives a
                # perfectly good weekly reading. Worth saying out loud though —
                # a silently-absent window is exactly how the weekly one sat at
                # a wrong 0% without anyone noticing.
                log.warning(
                    "codex /status had no 5h limit line; weekly=%s%% — older "
                    "codex, or the label changed again",
                    week_pct,
                )

            return CodexUsageProbeResult(
                session_pct=session_pct,
                session_reset=session_reset,
                week_pct=week_pct,
                week_reset=week_reset,
                tier=tier,
                subscription_type=tier,
                # Keep the pane only when the WEEKLY read failed — that is the
                # one that makes the row useless. A missing 5h window is
                # reported but expected on an older codex, and storing 4KB of
                # pane every 30 minutes for it would be a slow leak.
                raw_pane=clean[-4000:] if week_pct is None else '',
                error=err,
                duration_ms=elapsed,
                fetched_at=now_utc_naive(),
            )
        except pexpect.exceptions.ExceptionPexpect as e:
            return _error_result(start, f'{e.__class__.__name__}: {e}')
        except FileNotFoundError:
            return _error_result(start, 'codex binary not on PATH')
        finally:
            if child is not None:
                try: child.sendcontrol('c')
                except Exception: pass
                time.sleep(0.3)
                try: child.terminate(force=True)
                except Exception: pass


def _error_result(start: float, err: str) -> CodexUsageProbeResult:
    return CodexUsageProbeResult(
        session_pct=None, session_reset=None,
        week_pct=None, week_reset=None,
        tier=None, subscription_type=None,
        raw_pane='', error=err,
        duration_ms=int((time.monotonic() - start) * 1000),
        fetched_at=now_utc_naive(),
    )


def _send_cmd(child: pexpect.spawn, cmd: str) -> None:
    """Type a slash-command and commit via CR. Char-by-char avoids Ink
    dropping keystrokes on bulk send."""
    for ch in cmd:
        child.send(ch)
        time.sleep(0.03)
    time.sleep(0.4)
    child.send('\r')


def _drain(child: pexpect.spawn, timeout: float = 0.5) -> str:
    """Read whatever's pending; return accumulated text. Never raises."""
    accum = ''
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            chunk = child.read_nonblocking(size=16384, timeout=0.3)
            if chunk:
                accum += chunk
        except pexpect.TIMEOUT:
            continue
        except pexpect.EOF:
            break
        except Exception:
            break
    return accum

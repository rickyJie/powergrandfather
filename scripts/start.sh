#!/usr/bin/env bash
# Production start: run uvicorn serving the API + built frontend statics.
# Usage: ./scripts/start.sh [host] [port]
# Requires conda env "csm" with deps installed and frontend already built (frontend/dist).

set -e

cd "$(dirname "$0")/.."
PROJECT_ROOT="$(pwd)"

HOST="${1:-127.0.0.1}"
PORT="${2:-8000}"
export CSM_HOST="$HOST"
export CSM_PORT="$PORT"

PIDFILE="$PROJECT_ROOT/csm.pid"
LOGFILE="$PROJECT_ROOT/csm.log"

if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "[start] already running (pid=$(cat "$PIDFILE"))"
  exit 0
fi

# Activate conda env if available.
if [ -f "$HOME/miniconda3/etc/profile.d/conda.sh" ]; then
  source "$HOME/miniconda3/etc/profile.d/conda.sh"
  conda activate csm
fi

# Ensure DB usable: pre-flight header check with auto-restore (see
# csm.core.db_guard). Catches the recurring "file is not a database"
# corruption before alembic produces its cryptic PRAGMA traceback, and
# restores the newest auto backup when one exists. Degrades to a no-op when
# csm itself is not importable in this environment (sandboxes / stubs) —
# alembic remains the gate there.
if ! PREFLIGHT_OUT=$(python -c "
try:
    from csm.core.db_guard import preflight
except Exception:
    print('[start] db_guard unavailable here — skipping preflight')
    raise SystemExit(0)
raise SystemExit(preflight())
" 2>&1); then
  echo "$PREFLIGHT_OUT" >&2
  echo "[start] db_guard preflight failed — see messages above" >&2
  exit 1
fi
[ -n "$PREFLIGHT_OUT" ] && echo "$PREFLIGHT_OUT"

# Ensure DB migrated.
if ! alembic upgrade head; then
  echo "[start] database migration failed — refusing to start with an incompatible schema" >&2
  exit 1
fi

# Ensure frontend built.
if [ ! -d "$PROJECT_ROOT/frontend/dist" ]; then
  echo "[start] frontend/dist missing; build first: cd frontend && npm install && npm run build"
fi

# TLS: OFF by default. The mobile companion connects over an SSH tunnel whose
# trust boundary IS the tunnel (ADR-0001), and its WebView loads plain
# http://localhost:<port>/m/ — a plaintext request onto a TLS socket fails the
# handshake, so serving HTTPS here makes the phone unusable. We therefore run
# plain HTTP unless TLS is explicitly opted into with CSM_ENABLE_TLS=1 (e.g. a
# desktop-only LAN box that wants navigator.clipboard.readText() for right-click
# paste over a LAN IP — a secure-context-gated API). When enabled, a cert+key
# pair must be present.
CERT="$PROJECT_ROOT/secrets/csm-cert.pem"
KEY="$PROJECT_ROOT/secrets/csm-key.pem"
SSL_ARGS=()
SCHEME="http"
if [ "${CSM_ENABLE_TLS:-}" = "1" ] && [ -f "$CERT" ] && [ -f "$KEY" ]; then
  SSL_ARGS=(--ssl-keyfile "$KEY" --ssl-certfile "$CERT")
  SCHEME="https"
fi

STARTUP_TIMEOUT_SEC="${CSM_STARTUP_TIMEOUT_SEC:-15}"
if ! [[ "$STARTUP_TIMEOUT_SEC" =~ ^[1-9][0-9]*$ ]]; then
  echo "[start] invalid CSM_STARTUP_TIMEOUT_SEC=$STARTUP_TIMEOUT_SEC (expected positive integer)" >&2
  exit 1
fi

echo "[start] uvicorn on ${SCHEME}://$HOST:$PORT (logs: $LOGFILE)"
if [ "$SCHEME" = "http" ]; then
  echo "[start] plain HTTP (mobile /m/ over SSH tunnel needs this). Desktop-only LAN box wanting right-click paste: CSM_ENABLE_TLS=1 ./scripts/start.sh (after ./scripts/gen-cert.sh)"
fi
# --timeout-keep-alive: uvicorn's default is 5s, which is exactly the console's
# worktime poll period — so every poll raced the server's idle close. On
# localhost the FIN lands instantly and the browser silently retries on a fresh
# connection, which is why this was invisible for months. Through the SSH
# tunnel the FIN is delayed by the forwarder, so the browser writes the request
# into a socket it still believes is open: the write succeeds locally, the
# remote channel is already gone, and no response ever comes. Measured
# 2026-09-01 over 8 days of paired client/server perf records: 3737 of 3969
# client-side failures never reached the server at all (no first byte, no
# server record), and 100% of them coincided with OTHER requests being served
# fine through the same tunnel within +/-10s — the tunnel never dropped, it
# just lost whichever requests picked a poisoned pooled connection.
# /api/hooks/* — the one path that never reuses a connection and never
# traverses the tunnel — failed 0 times out of 6721.
# 75s exceeded every client-side interval (worktime poll 5s, WS ping 25s,
# worktime heartbeat 30s) so the server never closed first while the tab was
# active, and it cut the measured failure rate from ~7% to ~2.5%.
#
# Raised to 620s on 2026-09-10, because exceeding the client's POLL interval is
# the wrong bound — what matters is the browser's IDLE SOCKET lifetime, which
# is ~300s in Chrome. Between 75s and 300s the browser still held sockets it
# believed were open and the server had already closed, and through the tunnel
# that close does not reach it. Measured over 10159 successful connection
# reuses: 5 at 70-75s idle, and then a cliff — ZERO above 75s, exactly the
# configured value. 26% of the remaining timeouts followed 1-30 minutes of
# browser silence, i.e. land squarely in that window. 620s puts the server
# beyond any socket the browser will still offer, so the browser is always the
# one that closes. It also drains the CLOSE_WAIT pile the forwarder keeps: 46
# such sockets against 24 established, one per connection the server closed
# and the browser had not.
# Cost is idle connections held longer — for a single-user local console that
# is a handful of sockets.
nohup uvicorn csm.main:app --host "$HOST" --port "$PORT" --log-level info \
  --timeout-keep-alive 620 \
  "${SSL_ARGS[@]}" \
  > "$LOGFILE" 2>&1 &
UVICORN_PID=$!
echo "$UVICORN_PID" > "$PIDFILE"
echo "[start] pid=$UVICORN_PID"

# Readiness gate: a PID can still be alive while uvicorn is finishing startup,
# then die on a late bind/import failure. Do not report success until the real
# API answers. Python is already a hard dependency, so the probe does not add
# a curl requirement to the installer.
case "$HOST" in
  0.0.0.0) PROBE_HOST="127.0.0.1" ;;
  ::|\[::\]) PROBE_HOST="[::1]" ;;
  *) PROBE_HOST="$HOST" ;;
esac
HEALTH_URL="${SCHEME}://${PROBE_HOST}:${PORT}/api/health"
STARTUP_DEADLINE=$((SECONDS + STARTUP_TIMEOUT_SEC))
HEALTHY=0
while kill -0 "$UVICORN_PID" 2>/dev/null && (( SECONDS < STARTUP_DEADLINE )); do
  if CSM_STARTUP_HEALTH_URL="$HEALTH_URL" python -c '
import os, ssl, urllib.request
url = os.environ["CSM_STARTUP_HEALTH_URL"]
request = urllib.request.Request(url, headers={"X-CSM-Client": "1"})
context = ssl._create_unverified_context() if url.startswith("https://") else None
with urllib.request.urlopen(request, timeout=1, context=context) as response:
    if response.status != 200:
        raise SystemExit(1)
' >/dev/null 2>&1; then
    HEALTHY=1
    break
  fi
  sleep 0.25
done

if [ "$HEALTHY" != "1" ]; then
  echo "[start] server did not become healthy within ${STARTUP_TIMEOUT_SEC}s — dumping last 20 lines of $LOGFILE:" >&2
  echo "---8<--- csm.log tail ---8<---" >&2
  tail -n 20 "$LOGFILE" >&2 || true
  echo "---8<--- end ---8<---" >&2
  if kill -0 "$UVICORN_PID" 2>/dev/null; then
    kill -TERM "$UVICORN_PID" 2>/dev/null || true
  fi
  rm -f "$PIDFILE"
  exit 1
fi
echo "[start] healthy at $HEALTH_URL ✓"

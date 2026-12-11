#!/usr/bin/env bash
# Optional cron check, e.g. */5 * * * * /path/to/checkout/scripts/db_guard.sh
# Uses the startup guard's database path, recovery validation and instance lock.
set -euo pipefail

CSM_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$CSM_ROOT"
export PYTHONPATH="$CSM_ROOT/backend${PYTHONPATH:+:$PYTHONPATH}"

csm_python=python3
if [[ -x "$HOME/miniconda3/envs/csm/bin/python" ]]; then
    csm_python="$HOME/miniconda3/envs/csm/bin/python"
fi

exec "$csm_python" - <<'PY'
from csm.config import settings
from csm.core.db_guard import header_ok, preflight

path = settings.resolved_db_path()
if path.exists() and not header_ok(path):
    raise SystemExit(preflight())
PY

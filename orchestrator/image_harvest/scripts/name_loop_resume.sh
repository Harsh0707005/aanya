#!/usr/bin/env bash
# Resume the in-flight harvest run recorded in loop_state (last_run_id).
set -euo pipefail

AANYA_ROOT="${AANYA_ROOT:-/opt/aanya}"
LOG_DIR="${AANYA_HARVEST_LOG_DIR:-${AANYA_ROOT}/harvest_logs}"
PYTHON="${AANYA_ROOT}/.venv/bin/python"

if [[ -f "${AANYA_ROOT}/.env" ]]; then
  # shellcheck disable=SC1091
  set -a
  # shellcheck disable=SC1090
  source "${AANYA_ROOT}/.env"
  set +a
fi

cd "${AANYA_ROOT}"

# Refuse if a crawler is already live (one process per IP).
if pgrep -f "orchestrator.image_harvest.cli (name-loop|harvest-|resume-run)" >/dev/null 2>&1; then
  echo "error: an image_harvest crawler is already running — refuse to start a second one."
  exit 1
fi

run_id="$("${PYTHON}" - <<'PY'
from orchestrator.image_harvest import store
state = store.loop_state_get("name_loop") or {}
rid = state.get("last_run_id")
print(rid if rid is not None else "")
PY
)"

if [[ -z "${run_id}" ]]; then
  echo "error: no last_run_id in image_harvest.loop_state (key=name_loop)"
  exit 1
fi

echo "Resuming harvest run #${run_id} from loop_state…"
exec "${PYTHON}" -m orchestrator.image_harvest.cli resume-run "${run_id}"

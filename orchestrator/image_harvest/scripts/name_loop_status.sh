#!/usr/bin/env bash
# Process + loop state + queue stats + corpus counts + tail of the log.
set -euo pipefail

AANYA_ROOT="${AANYA_ROOT:-/opt/aanya}"
LOG_DIR="${AANYA_HARVEST_LOG_DIR:-${AANYA_ROOT}/harvest_logs}"
LOG_FILE="${LOG_DIR}/name-loop.log"
PID_FILE="${LOG_DIR}/name-loop.pid"
PYTHON="${AANYA_ROOT}/.venv/bin/python"

if [[ -f "${AANYA_ROOT}/.env" ]]; then
  # shellcheck disable=SC1091
  set -a
  # shellcheck disable=SC1090
  source "${AANYA_ROOT}/.env"
  set +a
fi

cd "${AANYA_ROOT}"

echo "=== process ==="
if [[ -f "${PID_FILE}" ]]; then
  pid="$(cat "${PID_FILE}" 2>/dev/null || true)"
  if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then
    echo "running pid=${pid}"
    ps -p "${pid}" -o pid,etime,command 2>/dev/null || true
  else
    echo "pid file present (${pid:-empty}) but process not alive"
  fi
else
  echo "no pid file at ${PID_FILE}"
fi
pgrep -af "orchestrator.image_harvest.cli name-loop" 2>/dev/null || echo "(no matching pgrep)"

echo
echo "=== loop state / queue / corpus ==="
"${PYTHON}" -m orchestrator.image_harvest.cli name-loop-status || true

echo
echo "=== log tail (${LOG_FILE}) ==="
if [[ -f "${LOG_FILE}" ]]; then
  tail -n 40 "${LOG_FILE}"
else
  echo "(no log yet)"
fi

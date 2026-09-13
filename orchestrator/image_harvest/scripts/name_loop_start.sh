#!/usr/bin/env bash
# Start the self-expanding name-seeded harvest loop (detached).
# Refuses to start if another image_harvest crawler is already running.
#
# All command-line arguments are forwarded ("$@") to the name-loop CLI, e.g.:
#   name_loop_start.sh --names-per-cycle 12 --label x
#   name_loop_start.sh --cycles 1 --offline-names
set -euo pipefail

AANYA_ROOT="${AANYA_ROOT:-/opt/aanya}"
LOG_DIR="${AANYA_HARVEST_LOG_DIR:-${AANYA_ROOT}/harvest_logs}"
LOG_FILE="${LOG_DIR}/name-loop.log"
PID_FILE="${LOG_DIR}/name-loop.pid"
STOP_FILE="${IMAGE_HARVEST_NAME_LOOP_STOP_FILE:-${LOG_DIR}/name_loop.stop}"
PYTHON="${AANYA_ROOT}/.venv/bin/python"

if [[ -f "${AANYA_ROOT}/.env" ]]; then
  # shellcheck disable=SC1091
  set -a
  # shellcheck disable=SC1090
  source "${AANYA_ROOT}/.env"
  set +a
fi

cd "${AANYA_ROOT}"
mkdir -p "${LOG_DIR}"

# Refuse if another harvest crawler is already live.
if pgrep -f "orchestrator.image_harvest.cli (name-loop|harvest-)" >/dev/null 2>&1 \
  || pgrep -f "orchestrator.image_harvest.loop" >/dev/null 2>&1; then
  echo "error: an image_harvest crawler is already running — refuse to start a second one."
  echo "Check: pgrep -af image_harvest ; cat ${PID_FILE} 2>/dev/null"
  exit 1
fi

if [[ -f "${PID_FILE}" ]]; then
  old_pid="$(cat "${PID_FILE}" 2>/dev/null || true)"
  if [[ -n "${old_pid}" ]] && kill -0 "${old_pid}" 2>/dev/null; then
    echo "error: name-loop already running (pid ${old_pid})."
    exit 1
  fi
  rm -f "${PID_FILE}"
fi

# Clear a stale stop file so a fresh start isn't immediately halted.
rm -f "${STOP_FILE}"

export IMAGE_HARVEST_NAME_LOOP_STOP_FILE="${STOP_FILE}"

# Show what we will forward so silent-default launches are obvious.
if [[ "$#" -gt 0 ]]; then
  echo "name-loop args: $*"
else
  echo "name-loop args: (none — CLI / env defaults)"
fi

# Detached launch: setsid + nohup so logout / terminal close won't kill it.
# One process only — run_loop itself never spawns parallel harvest runs.
# "$@" forwards every operator flag to the CLI (names-per-cycle, label, …).
setsid nohup "${PYTHON}" -m orchestrator.image_harvest.cli name-loop "$@" \
  >>"${LOG_FILE}" 2>&1 < /dev/null &
pid=$!
echo "${pid}" >"${PID_FILE}"
echo "name-loop started pid=${pid} log=${LOG_FILE} stop_file=${STOP_FILE}"

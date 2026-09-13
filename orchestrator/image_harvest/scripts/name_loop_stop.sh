#!/usr/bin/env bash
# Touch the stop file, wait for a clean exit, then SIGTERM, then SIGKILL.
# The in-flight harvest run stays resumable in Postgres.
set -euo pipefail

AANYA_ROOT="${AANYA_ROOT:-/opt/aanya}"
LOG_DIR="${AANYA_HARVEST_LOG_DIR:-${AANYA_ROOT}/harvest_logs}"
PID_FILE="${LOG_DIR}/name-loop.pid"
STOP_FILE="${IMAGE_HARVEST_NAME_LOOP_STOP_FILE:-${LOG_DIR}/name_loop.stop}"
PYTHON="${AANYA_ROOT}/.venv/bin/python"
WAIT_SECS="${NAME_LOOP_STOP_WAIT:-30}"

if [[ -f "${AANYA_ROOT}/.env" ]]; then
  # shellcheck disable=SC1091
  set -a
  # shellcheck disable=SC1090
  source "${AANYA_ROOT}/.env"
  set +a
fi

cd "${AANYA_ROOT}"
mkdir -p "${LOG_DIR}"

echo "Writing stop file: ${STOP_FILE}"
"${PYTHON}" -m orchestrator.image_harvest.cli name-loop-stop || {
  mkdir -p "$(dirname "${STOP_FILE}")"
  date -u +"stop requested at %Y-%m-%dT%H:%M:%SZ" >"${STOP_FILE}"
}

pid=""
if [[ -f "${PID_FILE}" ]]; then
  pid="$(cat "${PID_FILE}" 2>/dev/null || true)"
fi

if [[ -z "${pid}" ]] || ! kill -0 "${pid}" 2>/dev/null; then
  echo "No live name-loop process found. Stop file is in place for the next start."
  echo "Any paused/running harvest run remains resumable:"
  echo "  ${AANYA_ROOT}/orchestrator/image_harvest/scripts/name_loop_resume.sh"
  exit 0
fi

echo "Waiting up to ${WAIT_SECS}s for pid ${pid} to exit cleanly…"
for ((i = 0; i < WAIT_SECS; i++)); do
  if ! kill -0 "${pid}" 2>/dev/null; then
    echo "Exited cleanly."
    rm -f "${PID_FILE}"
    echo "In-flight run (if any) stays resumable via name_loop_resume.sh / resume-run."
    exit 0
  fi
  sleep 1
done

echo "Still running — sending SIGTERM to ${pid}"
kill -TERM "${pid}" 2>/dev/null || true
for ((i = 0; i < 15; i++)); do
  if ! kill -0 "${pid}" 2>/dev/null; then
    echo "Stopped after SIGTERM."
    rm -f "${PID_FILE}"
    echo "Run stays resumable: name_loop_resume.sh (reads last_run_id from loop_state)."
    exit 0
  fi
  sleep 1
done

echo "Still running — sending SIGKILL to ${pid}"
kill -KILL "${pid}" 2>/dev/null || true
rm -f "${PID_FILE}"
echo "Force-killed. The harvest run row is still in image_harvest.runs and can be"
echo "resumed with: ${AANYA_ROOT}/orchestrator/image_harvest/scripts/name_loop_resume.sh"

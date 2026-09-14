#!/usr/bin/env bash
# Start the Instagram profile harvest runner as a DETACHED OS process.
#
#   instagram_harvest_start.sh --start-username maayapesu
#   instagram_harvest_start.sh --start-username maayapesu --pacing-seconds 6 --batch-size 5
#
# It survives this shell/task ending (setsid + nohup), writes its own pidfile,
# holds a single-instance lock, logs to $STATE_DIR/runner.log and walks with no
# depth cap and no profile-count cap until `instagram_harvest_stop.sh`.
set -euo pipefail

AANYA_ROOT="${AANYA_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)}"
STATE_DIR="${INSTAGRAM_HARVEST_STATE_DIR:-$HOME/.aanya/instagram_harvest}"
LOG_FILE="$STATE_DIR/runner.log"
PID_FILE="$STATE_DIR/runner.pid"
STOP_FILE="$STATE_DIR/stop"
PYTHON="${AANYA_PYTHON:-$AANYA_ROOT/.venv/bin/python}"

if [[ -f "$AANYA_ROOT/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  . "$AANYA_ROOT/.env"
  set +a
fi

cd "$AANYA_ROOT"
mkdir -p "$STATE_DIR"
[[ -x "$PYTHON" ]] || PYTHON="$(command -v python3)"

# Refuse a second runner (the runner itself also takes an flock).
if [[ -f "$PID_FILE" ]]; then
  old_pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [[ -n "${old_pid:-}" ]] && kill -0 "$old_pid" 2>/dev/null; then
    echo "error: instagram harvest runner already running (pid $old_pid)."
    echo "       stop it with: $AANYA_ROOT/orchestrator/tools/scripts/instagram_harvest_stop.sh"
    exit 1
  fi
  rm -f "$PID_FILE"
fi
if pgrep -f "orchestrator.tools.instagram_harvest_runner" >/dev/null 2>&1; then
  echo "error: an instagram_harvest_runner process is already alive:"
  pgrep -af "orchestrator.tools.instagram_harvest_runner" || true
  exit 1
fi

rm -f "$STOP_FILE"
export INSTAGRAM_HARVEST_STATE_DIR="$STATE_DIR"

echo "instagram harvest: launching detached (unbounded walk)"
echo "  python:    $PYTHON"
echo "  state dir: $STATE_DIR"
echo "  log:       $LOG_FILE"
if [[ "$#" -gt 0 ]]; then
  echo "  args:      $*"
else
  echo "  args:      (none — resuming from state; pass --start-username on a first launch)"
fi

# Detached launch: the runner re-execs itself with start_new_session=True (its
# own session + process group, stdio to the log file), so it survives this
# shell, the task and the terminal. macOS has no `setsid`; --detach is portable.
if ! "$PYTHON" -u -m orchestrator.tools.instagram_harvest_runner \
  --log-file "$LOG_FILE" --detach "$@"; then
  echo "error: could not start the detached runner — tail of $LOG_FILE:"
  tail -n 30 "$LOG_FILE" 2>/dev/null || true
  rm -f "$PID_FILE"
  exit 1
fi

pid="$(cat "$PID_FILE" 2>/dev/null || true)"
if [[ -n "${pid:-}" ]] && kill -0 "$pid" 2>/dev/null; then
  echo "started pid=$pid log=$LOG_FILE"
  echo "status: $AANYA_ROOT/orchestrator/tools/scripts/instagram_harvest_status.sh"
  echo "stop:   $AANYA_ROOT/orchestrator/tools/scripts/instagram_harvest_stop.sh"
else
  echo "error: no live runner pid in $PID_FILE"
  exit 1
fi

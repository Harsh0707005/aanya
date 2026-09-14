#!/usr/bin/env bash
# Stop the runner cleanly via its pidfile: stop file → wait → SIGTERM → SIGKILL.
# The runner flushes its buffered batch and checkpoints state before exiting.
set -euo pipefail

AANYA_ROOT="${AANYA_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)}"
STATE_DIR="${INSTAGRAM_HARVEST_STATE_DIR:-$HOME/.aanya/instagram_harvest}"
PID_FILE="$STATE_DIR/runner.pid"
PYTHON="${AANYA_PYTHON:-$AANYA_ROOT/.venv/bin/python}"
[[ -x "$PYTHON" ]] || PYTHON="$(command -v python3)"

cd "$AANYA_ROOT"
export INSTAGRAM_HARVEST_STATE_DIR="$STATE_DIR"

"$PYTHON" -m orchestrator.tools.instagram_harvest_runner --stop || true

if [[ -f "$PID_FILE" ]]; then
  pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [[ -n "${pid:-}" ]] && kill -0 "$pid" 2>/dev/null; then
    echo "still alive after --stop — sending SIGTERM to $pid"
    kill -TERM "$pid" 2>/dev/null || true
    sleep 3
    kill -KILL "$pid" 2>/dev/null || true
  fi
  rm -f "$PID_FILE"
fi
echo "Remaining runner processes:"
pgrep -af "orchestrator.tools.instagram_harvest_runner" 2>/dev/null || echo "(none)"

#!/usr/bin/env bash
# Live status: pid, lock, stop file, counters, frontier, and a log tail.
set -euo pipefail

AANYA_ROOT="${AANYA_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)}"
STATE_DIR="${INSTAGRAM_HARVEST_STATE_DIR:-$HOME/.aanya/instagram_harvest}"
LOG_FILE="$STATE_DIR/runner.log"
PID_FILE="$STATE_DIR/runner.pid"
PYTHON="${AANYA_PYTHON:-$AANYA_ROOT/.venv/bin/python}"
[[ -x "$PYTHON" ]] || PYTHON="$(command -v python3)"

cd "$AANYA_ROOT"
export INSTAGRAM_HARVEST_STATE_DIR="$STATE_DIR"

echo "=== process ==="
if [[ -f "$PID_FILE" ]]; then
  pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [[ -n "${pid:-}" ]] && kill -0 "$pid" 2>/dev/null; then
    echo "running pid=$pid"
    ps -p "$pid" -o pid,etime,rss,command 2>/dev/null || true
  else
    echo "pid file present (${pid:-empty}) but process is not alive"
  fi
else
  echo "no pid file at $PID_FILE"
fi
pgrep -af "orchestrator.tools.instagram_harvest_runner" 2>/dev/null || echo "(no matching pgrep)"

echo
echo "=== harvest state ==="
"$PYTHON" -m orchestrator.tools.instagram_harvest_runner --status || true

echo
echo "=== log tail ($LOG_FILE) ==="
if [[ -f "$LOG_FILE" ]]; then
  tail -n 25 "$LOG_FILE"
else
  echo "(no log yet)"
fi

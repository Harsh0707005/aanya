#!/usr/bin/env bash
# free_worker_slots.sh — prints FREE=<n>, how many of the worker slots are idle.
# Used as the zero-LLM precheck for the "Acme Reports brand pipeline" schedule, so the
# refill worker is only dispatched when there is actually a slot for the work it creates.
# A tick that prints FREE=0 costs nothing and wakes no model.
set -uo pipefail

ENVF=/Users/harshmaster/Desktop/Projects/agent/.env
# include_monitors=true: /tasks hides schedule/watcher-sourced runs by default,
# but every Acme Reports pipeline worker is dispatched via schedule_task, so
# without this every one of them would be invisible to this precheck.
API="http://127.0.0.1:8010/tasks?include_monitors=true"
CAP=${AANYA_MAX_WORKERS:-5}

TOK=$(grep -E '^AANYA_API_TOKEN' "$ENVF" 2>/dev/null | head -1 | sed 's/^AANYA_API_TOKEN=//' | tr -d '"' | tr -d "'")
if [ -z "${TOK:-}" ]; then
  echo "FREE=0 (no token; cannot read slot state)"
  exit 0
fi

curl -s --max-time 8 -H "Authorization: Bearer $TOK" "$API" | CAP="$CAP" python3 -c '
import json, os, sys
cap = int(os.environ.get("CAP", "5"))
try:
    tasks = json.load(sys.stdin).get("tasks", [])
except Exception:
    print("FREE=0 (could not parse /tasks)")
    raise SystemExit
running = [t.get("id") for t in tasks if t.get("status") == "running"]
print("FREE=%d" % max(0, cap - len(running)))
print("RUNNING=%d/%d %s" % (len(running), cap, ",".join(str(r) for r in running)), file=sys.stderr)
'

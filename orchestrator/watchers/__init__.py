"""Event-driven watcher system — a small always-on local daemon
(orchestrator/watchers/daemon.py) that runs pluggable watcher "sources"
(orchestrator/watchers/sources/) and, when one fires, dispatches the event
straight into aanya's existing background-task runner so it's handled
autonomously, exactly like any other task.

This package is intentionally heavier than orchestrator/tools/watchers.py
(the aanya-facing control tool): it pulls in the task runner, the Postgres
store, and whichever watcher sources need a live browser or a long-lived
connection. Only the DAEMON process (`python -m orchestrator.watchers.daemon`,
or console script `aanya-watchers`) imports this package for real; the
control tool talks to that process over plain HTTP on 127.0.0.1, so the main
aanya process (voice/chat/server) never needs to load any of this.
"""

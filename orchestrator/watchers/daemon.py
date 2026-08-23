"""The always-on watcher daemon — a small FastAPI app bound to 127.0.0.1
ONLY, never exposed beyond this machine. It owns the live watcher threads
(orchestrator/watchers/manager.py) and is the thing orchestrator/tools/
watchers.py's `manage_watchers` tool talks to over plain HTTP.

Why a separate process rather than a thread inside aanya-voice/aanya-chat/
aanya-server: watcher sources like Gmail IMAP IDLE (a long-lived push
connection) and the browser DOM observer need to keep running even when no
interactive aanya session is open — the exact same reasoning `aanya-
scheduler` already exists for as its own standalone process alongside the
in-process schedules/runner.py thread (see orchestrator/scheduler_cli.py).

No bearer-auth here (unlike orchestrator/server.py): this binds ONLY to
127.0.0.1 and is never reverse-proxied or exposed off this machine, so
anything that can reach it is already local. server.py's token+lockout
machinery exists specifically for a server sitting behind a public proxy —
overkill for a strictly-loopback daemon, and importing it would need this
daemon to load AANYA_API_TOKEN/AWS-style rate-limit state for no benefit.
If this daemon is ever exposed beyond localhost, add that auth layer first.

Run it directly:  python -m orchestrator.watchers.daemon
Or via the console script:  aanya-watchers
Or let aanya start it itself: the `manage_watchers` tool's `daemon_start`
action spawns exactly this as a detached background process — see
orchestrator/tools/watchers.py.

launchd (optional, to have it come up at login like aanya-scheduler):
create ~/Library/LaunchAgents/com.aanya.watchers.plist with a
ProgramArguments of [<venv>/bin/python, -m, orchestrator.watchers.daemon],
WorkingDirectory set to this repo root (so .env is found), RunAtLoad true,
KeepAlive true, and StandardOutPath/StandardErrorPath under
~/Library/Logs/aanya/. `launchctl load` it once. Not written to disk here —
same reasoning as aanya-autostart's own plist: this is a machine-specific,
opt-in step for the user to take (see orchestrator/autostart.py for how the
existing aanya-voice login-item setup builds and installs its own).
"""

from __future__ import annotations

import os
import sys

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from . import store
from .base import all_watcher_types
from .manager import manager

app = FastAPI(title="aanya-watchers", docs_url=None, redoc_url=None, openapi_url=None)


class CreateWatcherRequest(BaseModel):
    type: str
    name: str
    config: dict = {}
    instructions: str = ""


@app.on_event("startup")
def _startup() -> None:
    manager().resume_all()


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "watchers": len(store.list_watchers())}


@app.get("/types")
def list_types() -> dict:
    return {
        "types": [
            {"name": name, "description": cls.description, "config_schema": cls.config_schema}
            for name, cls in sorted(all_watcher_types().items())
        ]
    }


@app.get("/watchers")
def list_watchers() -> dict:
    return {"watchers": manager().list()}


@app.post("/watchers")
def create_watcher(req: CreateWatcherRequest) -> dict:
    result = manager().create(req.type, req.name, req.config, req.instructions)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.get("/watchers/{watcher_id}")
def get_watcher(watcher_id: int) -> dict:
    result = manager().status(watcher_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"no watcher #{watcher_id}")
    return result


@app.post("/watchers/{watcher_id}/start")
def start_watcher(watcher_id: int) -> dict:
    result = manager().start(watcher_id)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@app.post("/watchers/{watcher_id}/stop")
def stop_watcher(watcher_id: int) -> dict:
    return manager().stop(watcher_id)


@app.delete("/watchers/{watcher_id}")
def delete_watcher(watcher_id: int) -> dict:
    return manager().remove(watcher_id)


@app.get("/watchers/{watcher_id}/events")
def watcher_events(watcher_id: int, limit: int = 20) -> dict:
    return {"events": store.recent_events(watcher_id, limit)}


def main() -> None:
    from dotenv import load_dotenv
    import uvicorn

    load_dotenv()
    host = "127.0.0.1"
    port = int(os.environ.get("AANYA_WATCHER_PORT", "8791"))
    print(f"[watchers] daemon listening on {host}:{port}", file=sys.stderr, flush=True)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()

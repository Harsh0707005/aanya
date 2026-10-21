"""The live in-process registry of running watcher instances, plus the
wake-up path: when a watcher fires, its event is handed straight to aanya's
existing background-task runner (orchestrator/tasks/runner.py) — the same
worker pool schedule_task and every other background trigger already uses —
tagged source_kind="watcher" so it's attributed correctly in history
(see memory/history.py's "watcher:" handling) without any special-casing
anywhere else in the agent loop.

Only ever imported by the daemon process itself (orchestrator/watchers/
daemon.py) — the aanya-facing tool (orchestrator/tools/watchers.py) talks to
that process over HTTP and never imports this module, so the main
voice/chat/server process stays free of this package's heavier imports
(the full core/tasks stack, and whichever watcher source needs a browser or
a long-lived connection).
"""

from __future__ import annotations

import json
import sys
import threading

from . import store
from .base import BaseWatcher, all_watcher_types, get_watcher_type, load_watcher_sources

load_watcher_sources()


def _build_request(name: str, type_name: str, payload: dict, instructions: str) -> str:
    payload_json = json.dumps(payload, default=str)[:4000]
    parts = [
        f"A watcher you set up ('{name}', type '{type_name}') just fired. "
        f"Event payload: {payload_json}",
    ]
    if instructions.strip():
        parts.append(f"What you should do when this fires: {instructions.strip()}")
    else:
        parts.append(
            "Handle this autonomously in a way that fits what this watcher is for "
            "(e.g. read/summarize new mail, look at what changed on the page, or "
            "draft a reply to a new message) and report the concrete outcome."
        )
    parts.append("Act now and report the concrete result — don't just acknowledge the event.")
    return "\n\n".join(parts)


class WatcherManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: dict[int, BaseWatcher] = {}

    # ---------------------------------------------------------------- CRUD

    def create(self, type_name: str, name: str, config: dict, instructions: str = "") -> dict:
        type_cls = get_watcher_type(type_name)
        if type_cls is None:
            known = ", ".join(sorted(all_watcher_types())) or "(none registered)"
            return {"error": f"unknown watcher type '{type_name}'. Known types: {known}"}

        name = (name or "").strip()
        if not name:
            return {"error": "name is required"}

        config = type_cls.normalize_config(dict(config or {}))
        err = type_cls.validate_config(config)
        if err:
            return {"error": f"invalid config for type '{type_name}': {err}"}

        preflight_err = type_cls.preflight(config)
        if preflight_err:
            return {"error": preflight_err}

        row = store.create_watcher(type_name, name, config, instructions or "")
        if row is None:
            return {"error": "could not save the watcher (the watcher store is unavailable)"}
        self._start_live(row)
        return {"watcher": self.status(row["id"])}

    def start(self, watcher_id: int) -> dict:
        row = store.get_watcher(watcher_id)
        if row is None:
            return {"error": f"no watcher #{watcher_id}"}
        with self._lock:
            already = self._live.get(watcher_id)
        if already is not None and already.is_alive():
            return {"ok": True, "message": "already running"}
        self._start_live(row)
        return {"ok": True}

    def stop(self, watcher_id: int) -> dict:
        with self._lock:
            inst = self._live.pop(watcher_id, None)
        if inst is not None:
            inst.stop()
        store.update_status(watcher_id, "stopped")
        return {"ok": True}

    def remove(self, watcher_id: int) -> dict:
        self.stop(watcher_id)
        store.delete_watcher(watcher_id)
        return {"ok": True}

    def list(self) -> list[dict]:
        return [self._describe(row) for row in store.list_watchers()]

    def status(self, watcher_id: int) -> dict | None:
        row = store.get_watcher(watcher_id)
        if row is None:
            return None
        return self._describe(row)

    def resume_all(self) -> None:
        """Restart every watcher that was 'running' before the daemon last
        stopped — so a daemon restart doesn't silently drop coverage."""
        for row in store.list_running():
            try:
                self._start_live(row)
            except Exception as exc:  # noqa: BLE001 — one bad resume shouldn't block the rest
                print(f"[watchers] warning: failed to resume watcher #{row['id']}: {exc}", file=sys.stderr)

    # ------------------------------------------------------------ internal

    def _start_live(self, row: dict) -> None:
        type_cls = get_watcher_type(row["type"])
        if type_cls is None:
            store.update_status(row["id"], "error", f"unknown watcher type '{row['type']}'")
            return
        watcher_id = row["id"]
        instance = type_cls(
            watcher_id, row["name"], row["config"], row.get("instructions", ""),
            emit=lambda payload, wid=watcher_id: self._on_event(wid, payload),
        )
        with self._lock:
            self._live[watcher_id] = instance
        instance.start()
        store.update_status(watcher_id, "running")

    def _on_event(self, watcher_id: int, payload: dict) -> None:
        row = store.get_watcher(watcher_id)
        name = row["name"] if row else f"watcher #{watcher_id}"
        type_name = row["type"] if row else "?"
        instructions = (row or {}).get("instructions") or ""

        store.log_event(watcher_id, payload)
        store.touch_last_event(watcher_id)

        from ..tasks import runner as task_runner

        request = _build_request(name, type_name, payload, instructions)
        # A watcher-dispatched task is owned by NO conversation. Pass
        # conversation_id=None EXPLICITLY (it is the default, but being explicit
        # is the point): the runner must never write this task's trail/outcome
        # onto a user's chat thread. See tasks/runner._persist_chat_trail — a task
        # with no conversation persists only to its own conversation-less source
        # record, never onto a conversation exchange. Watcher titles repeat on
        # every fire and local task ids reset per process, so a source-only
        # lookup could otherwise land on an unrelated chat.
        task_runner.dispatch(
            title=f"Watcher: {name}",
            request=request,
            source_kind="watcher",
            conversation_id=None,
        )

    def _describe(self, row: dict) -> dict:
        with self._lock:
            inst = self._live.get(row["id"])
        alive = inst.is_alive() if inst is not None else False
        last_error = (inst.last_error if inst is not None else None) or row.get("last_error")
        return {
            "id": row["id"],
            "type": row["type"],
            "name": row["name"],
            "status": row["status"],
            "alive": alive,
            "config": row["config"],
            "instructions": row.get("instructions", ""),
            "last_event_at": row.get("last_event_at"),
            "last_error": last_error,
            "created_at": row.get("created_at"),
        }


_MANAGER = WatcherManager()


def manager() -> WatcherManager:
    return _MANAGER

"""Persist HUD/session state across ``aanya-reload`` restarts — not cold starts.

The auto-reloader kills and respawns the agent when code/config changes. Memory
and exchanges already live in Postgres, but the on-screen HUD conversation and
the in-process session id are process-local and would otherwise wipe on every
restart — looking like a brand-new launch.

Flow:
  1. The agent writes a small snapshot to ``~/.aanya/reload_session.json``
     whenever the HUD turns (or conversation id) change.
  2. When the reloader restarts after a file-change kill, it sets
     ``AANYA_IS_RELOAD=1`` on the new child.
  3. The child calls ``begin_or_restore()`` once at startup: with the flag set
     it loads and **consumes** the snapshot; without it (manual / cold start)
     it discards any leftover file and starts fresh.

Best-effort throughout — a missing/corrupt snapshot or a write failure must
never break voice or the HUD. The snapshot lives under ``~/.aanya/`` (outside
the watched repo tree) so writing it cannot itself trigger another reload.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any

STATE_DIR = Path.home() / ".aanya"
STATE_PATH = STATE_DIR / "reload_session.json"
_ENV_FLAG = "AANYA_IS_RELOAD"

_lock = threading.Lock()
_session_id: str | None = None
_conversation_id: str | None = None
_turns: list[tuple[str, str]] = []
_pill_origin: tuple[float, float] | None = None
_started = False


def is_reload() -> bool:
    """True when this process was respawned by ``aanya-reload`` after a
    file-change restart (not a cold / manual launch)."""
    return os.environ.get(_ENV_FLAG, "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def session_id() -> str | None:
    return _session_id


def conversation_id() -> str | None:
    return _conversation_id


def turns() -> list[tuple[str, str]]:
    with _lock:
        return list(_turns)


def pill_origin() -> tuple[float, float] | None:
    return _pill_origin


def begin_or_restore() -> dict[str, Any] | None:
    """Call once at process start.

    Returns the restored snapshot dict when this is an auto-reload (and
    consumes the file + clears ``AANYA_IS_RELOAD`` so child tools don't inherit
    it). Returns ``None`` on a cold start, after discarding any leftover
    snapshot so a previous crash/reload can't leak into a manual launch.
    """
    global _session_id, _conversation_id, _turns, _pill_origin, _started
    with _lock:
        if _started:
            if is_reload() and _session_id:
                return {
                    "session_id": _session_id,
                    "conversation_id": _conversation_id,
                    "turns": [{"role": r, "text": t} for r, t in _turns],
                    "pill_origin": (
                        list(_pill_origin) if _pill_origin is not None else None
                    ),
                }
            return None
        _started = True

        if is_reload():
            data = _read_unlocked()
            _clear_file_unlocked()
            # Don't leave the flag for tools / nested processes.
            os.environ.pop(_ENV_FLAG, None)
            if data is not None:
                _session_id = str(data.get("session_id") or "") or str(uuid.uuid4())
                _conversation_id = data.get("conversation_id") or None
                if _conversation_id is not None:
                    _conversation_id = str(_conversation_id)
                _turns = _parse_turns(data.get("turns"))
                _pill_origin = _parse_origin(data.get("pill_origin"))
                return {
                    "session_id": _session_id,
                    "conversation_id": _conversation_id,
                    "turns": [{"role": r, "text": t} for r, t in _turns],
                    "pill_origin": (
                        list(_pill_origin) if _pill_origin is not None else None
                    ),
                }

        # Cold / manual start — never restore, even if a file is sitting around.
        _clear_file_unlocked()
        os.environ.pop(_ENV_FLAG, None)
        _session_id = str(uuid.uuid4())
        _conversation_id = None
        _turns = []
        _pill_origin = None
        return None


def set_conversation_id(conversation_id: str | None) -> None:
    """Remember the active conversation thread and persist it."""
    global _conversation_id
    with _lock:
        _conversation_id = conversation_id or None
        _persist_unlocked()


def set_pill_origin(origin: tuple[float, float] | None) -> None:
    global _pill_origin
    with _lock:
        _pill_origin = origin
        _persist_unlocked()


def note_turn(role: str, text: str) -> None:
    """Append one HUD turn and write the snapshot (capped like the HUD)."""
    role = (role or "").strip()
    text = (text or "").strip()
    if not role or not text:
        return
    with _lock:
        if _session_id is None:
            # begin_or_restore wasn't called yet — still record so a late
            # init can pick turns up if someone wires it differently.
            _ensure_session_unlocked()
        _turns.append((role, text))
        if len(_turns) > 14:  # match hud.panel._TURN_LIMIT
            del _turns[:-14]
        _persist_unlocked()


def replace_turns(turns: list[tuple[str, str]]) -> None:
    """Replace the in-memory turn list (e.g. after a bulk restore into HUD)."""
    with _lock:
        _ensure_session_unlocked()
        cleaned: list[tuple[str, str]] = []
        for role, text in turns:
            r = (role or "").strip()
            t = (text or "").strip()
            if r and t:
                cleaned.append((r, t))
        _turns = cleaned[-14:]
        _persist_unlocked()


def clear() -> None:
    """Drop the on-disk snapshot (in-memory session stays). Used by tests."""
    with _lock:
        _clear_file_unlocked()


def _reset_for_tests() -> None:
    """Wipe module state so tests can call begin_or_restore() afresh."""
    global _session_id, _conversation_id, _turns, _pill_origin, _started
    with _lock:
        _clear_file_unlocked()
        _session_id = None
        _conversation_id = None
        _turns = []
        _pill_origin = None
        _started = False


def _ensure_session_unlocked() -> None:
    global _session_id
    if _session_id is None:
        _session_id = str(uuid.uuid4())


def _parse_turns(raw: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip()
        text = str(item.get("text") or "").strip()
        if role and text:
            out.append((role, text))
    return out[-14:]


def _parse_origin(raw: Any) -> tuple[float, float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    try:
        return (float(raw[0]), float(raw[1]))
    except (TypeError, ValueError):
        return None


def _read_unlocked() -> dict[str, Any] | None:
    try:
        data = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _clear_file_unlocked() -> None:
    try:
        STATE_PATH.unlink(missing_ok=True)
    except OSError:
        pass


def _persist_unlocked() -> None:
    if _session_id is None:
        return
    payload = {
        "session_id": _session_id,
        "conversation_id": _conversation_id,
        "turns": [{"role": r, "text": t} for r, t in _turns],
        "pill_origin": list(_pill_origin) if _pill_origin is not None else None,
    }
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        tmp.replace(STATE_PATH)
    except OSError:
        pass

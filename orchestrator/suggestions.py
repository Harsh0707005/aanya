"""Personal suggestions for the new-chat screen.

Instead of three fixed prompts, the empty chat offers things this person is
likely to want right now, drawn from what aanya knows about them: what they
asked lately, their recent conversations, their projects, standing jobs and
remembered facts. One cheap model call turns that into 4 short prompts
written the way the person would type them, plus their first name when it's
known (the account name is often a placeholder like "owner").

Cached per person for a few hours (memory + a small file, so a restart
doesn't make the first screen wait); stale entries are served at once and
refreshed in the background. Any failure falls back to plain defaults, never
an error on the screen.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path

from . import user_scope
from .providers.base import Message

ICONS = ("continue", "mail", "calendar", "code", "search", "folder", "chart", "doc", "task", "chat", "globe")
_TTL_S = float(os.environ.get("AANYA_SUGGESTIONS_TTL_HOURS", "3")) * 3600
_TIMEOUT_S = 12.0
_CACHE: dict[str, dict] = {}
_LOCK = threading.Lock()
_REFRESHING: set[str] = set()
# A person whose notes can't yet produce cards (new account, one memory) is
# not retried for a while. The app asks again every few seconds while its empty
# screen is open, and each ask used to start a model call.
_NO_RETRY_S = 600.0
_FAILED_AT: dict[str, float] = {}

DEFAULTS = [
    {"text": "What can you help me with?", "icon": "chat"},
    {"text": "Summarize what I worked on this week", "icon": "doc"},
    {"text": "What's on my calendar today?", "icon": "calendar"},
    {"text": "Find something on the web for me", "icon": "search"},
]

_SYSTEM = """You write the suggestion cards on a personal assistant's empty chat screen.
From what the assistant knows about this person, write exactly 4 suggestions they would
plausibly want to send right now. Make them specific to THEIR life and work (real project,
client, place and people names from the notes), not generic assistant demos.

Mix: 1-2 that pick up something they've been working on lately (shaped like "Check on
<their thing>" or "Draft the follow-up to <person> about <topic>", filled in from the notes),
and 2-3 useful new things that fit who they are and haven't been asked before. Each one:
- is written the way the person would type it, first person, imperative or a question;
- is 3-9 words, at most 60 characters, no trailing period;
- is safe to run as-is: nothing that sends, deletes, buys or publishes;
- never mentions how the assistant works, its tools, models or internal names;
- differs from the others.

Pick an icon for each from: continue, mail, calendar, code, search, folder, chart, doc, task, chat, globe
("continue" = picking up earlier work).

Also give the person's first name if the notes clearly state it, else null.

Reply with JSON only: {"name": "...", "suggestions": [{"text": "...", "icon": "..."}, ...]}"""


def _uid_key() -> str:
    uid = user_scope.current_user_id()
    return str(uid if uid is not None else user_scope.OWNER_USER_ID)


def _cache_file(key: str) -> Path:
    base = Path(os.environ.get("AANYA_HOME") or Path.home() / ".aanya") / "suggestions"
    return base / f"{re.sub(r'[^A-Za-z0-9_-]', '_', key)}.json"


def _load_cached(key: str) -> dict | None:
    with _LOCK:
        hit = _CACHE.get(key)
    if hit:
        return hit
    try:
        data = json.loads(_cache_file(key).read_text())
        if isinstance(data, dict) and data.get("suggestions"):
            with _LOCK:
                _CACHE[key] = data
            return data
    except Exception:
        pass
    return None


def _save(key: str, data: dict) -> None:
    with _LOCK:
        _CACHE[key] = data
    try:
        f = _cache_file(key)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(data))
    except Exception:
        pass


# ------------------------------------------------------------------ context

def _context() -> str:
    """What aanya knows that's worth suggesting from, as plain notes."""
    parts: list[str] = []
    try:
        from .memory import store

        conn = store._connect()
        if conn is not None:
            try:
                scope_sql, scope_params = user_scope.scope_clause("user_id")
                with conn.cursor() as cur:
                    cur.execute(
                        f"""SELECT query, created_at FROM exchanges
                            WHERE created_at >= now() - interval '14 days'
                              AND (source IS NULL OR source NOT LIKE 'task:%%' AND source NOT LIKE 'schedule:%%'
                                   AND source NOT LIKE 'watcher:%%' AND source NOT LIKE 'ephemeral:%%')
                              AND {scope_sql}
                            ORDER BY created_at DESC LIMIT 40""",
                        scope_params,
                    )
                    seen, asks = set(), []
                    for q, _ in cur.fetchall():
                        q = re.sub(r"\[Attached File:.*", "", (q or ""), flags=re.S).strip().replace("\n", " ")
                        if len(q) < 8 or q.lower() in seen:
                            continue
                        seen.add(q.lower())
                        asks.append(q[:160])
                    if asks:
                        parts.append("What they asked lately (newest first):\n" + "\n".join(f"- {a}" for a in asks[:20]))
                    cur.execute(
                        f"""SELECT content FROM memories
                            WHERE type IN ('user', 'project') AND superseded_by IS NULL
                              AND COALESCE(archived, false) = false AND {scope_sql}
                            ORDER BY COALESCE(last_accessed_at, created_at) DESC LIMIT 30""",
                        scope_params,
                    )
                    mems = [r[0].strip().replace("\n", " ")[:200] for r in cur.fetchall() if r[0]]
                    if mems:
                        parts.append("What they've told the assistant about themselves and their work:\n"
                                     + "\n".join(f"- {m}" for m in mems))
            finally:
                conn.close()
    except Exception as exc:
        print(f"[suggestions] memory read failed: {exc}", file=sys.stderr)
    try:
        from . import conversations

        titles = [c.get("title") for c in conversations.list_conversations(limit=12) if c.get("title")]
        if titles:
            parts.append("Recent conversation titles:\n" + "\n".join(f"- {t}" for t in titles))
    except Exception:
        pass
    try:
        from . import projects

        names = [p.get("name") for p in projects.all_projects() if p.get("name")]
        if names:
            parts.append("Their projects: " + ", ".join(names[:12]))
    except Exception:
        pass
    try:
        from .schedules import store as sched

        jobs = [j.get("title") for j in sched.all_schedules() if j.get("enabled") and j.get("title")]
        if jobs:
            parts.append("Things the assistant does for them on a schedule: " + ", ".join(jobs[:8]))
    except Exception:
        pass
    return "\n\n".join(parts)


# ------------------------------------------------------------------ generation

def _parse(text: str) -> dict | None:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return None
    out, seen = [], set()
    for s in data.get("suggestions") or []:
        if not isinstance(s, dict):
            continue
        t = re.sub(r"\s+", " ", str(s.get("text") or "")).strip().rstrip(".")
        if not (3 <= len(t) <= 70) or t.lower() in seen:
            continue
        seen.add(t.lower())
        icon = str(s.get("icon") or "chat").lower()
        out.append({"text": t, "icon": icon if icon in ICONS else "chat"})
    if len(out) < 2:
        return None
    name = data.get("name")
    name = str(name).strip().split()[0] if isinstance(name, str) and name.strip() else None
    if name and (len(name) > 30 or name.lower() in ("null", "none", "owner", "user")):
        name = None
    return {"name": name, "suggestions": out[:4]}


def _guard(data: dict) -> dict:
    """Never show internals on the first screen, whoever is looking."""
    try:
        from . import public_surface

        kept = []
        for s in data["suggestions"]:
            if public_surface.guard_text(s["text"]) == s["text"]:
                kept.append(s)
        data["suggestions"] = kept or list(DEFAULTS)
    except Exception:
        pass
    return data


def generate() -> dict | None:
    notes = _context()
    if not notes.strip():
        return None
    from .spoken import _load_provider

    box: dict = {}

    def call():
        try:
            provider = _load_provider()
            resp = provider.complete(
                messages=[Message(role="user", content="Notes about this person:\n\n" + notes[:12000])],
                tools=None, system=_SYSTEM,
            )
            box["text"] = getattr(resp, "content", "") or ""
        except Exception as exc:
            box["error"] = str(exc)

    th = threading.Thread(target=call, daemon=True)
    th.start()
    th.join(_TIMEOUT_S)
    if "text" not in box:
        if box.get("error"):
            print(f"[suggestions] generation failed: {box['error']}", file=sys.stderr)
        return None
    data = _parse(box["text"])
    return _guard(data) if data else None


def _refresh_async(key: str, uid) -> None:
    with _LOCK:
        if key in _REFRESHING:
            return
        _REFRESHING.add(key)

    def run():
        token = user_scope.set_current_user_id(uid)
        try:
            data = generate()
            if data:
                data["at"] = time.time()
                _save(key, data)
                _FAILED_AT.pop(key, None)
            else:
                _FAILED_AT[key] = time.time()
        finally:
            user_scope.reset_current_user_id(token)
            with _LOCK:
                _REFRESHING.discard(key)

    threading.Thread(target=run, name="suggestions", daemon=True).start()


def for_current_user(*, wait: bool = True) -> dict:
    """{"name", "suggestions": [{text, icon}], "personal": bool}."""
    key = _uid_key()
    cached = _load_cached(key)
    if cached:
        if time.time() - float(cached.get("at") or 0) > _TTL_S:
            _refresh_async(key, user_scope.current_user_id())
        return {**cached, "personal": True}
    if time.time() - _FAILED_AT.get(key, 0.0) < _NO_RETRY_S:
        return {"name": None, "suggestions": list(DEFAULTS), "personal": False}
    if wait:
        data = generate()
        if data:
            data["at"] = time.time()
            _save(key, data)
            return {**data, "personal": True}
        _FAILED_AT[key] = time.time()
    else:
        _refresh_async(key, user_scope.current_user_id())
    return {"name": None, "suggestions": list(DEFAULTS), "personal": False}

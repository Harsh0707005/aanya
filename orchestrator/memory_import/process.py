"""The import job: read the file, extract facts with the cheap model, save
them as ordinary memories.

Runs in a background thread bound to the uploader (start_background), holding
the reload busy marker so a code reload waits for it. Progress is written to
the import row after every part, which is what the app polls.

What bounds the cost: the person's own words plus a short clip of each reply
are read (parse.py), the
newest conversations go first, and the total is capped by
AANYA_IMPORT_MAX_CHARS (default 3,000,000 characters, about 150 model calls on
the cheap model). Anything past the cap is counted as skipped, not dropped
silently.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import user_scope
from ..providers.base import Message
from . import parse, store
from .prompts import EXTRACT_SYSTEM

UPLOAD = "upload"            # upload.zip / upload.json / upload.txt
_BATCH_CHARS = 20_000
_STATED_CHARS = 12_000
_MAX_FACTS_PER_PART = 40
_WORKERS = 4
_STALE_AFTER = timedelta(days=60)
_TYPES = {"user", "project", "feedback", "reference"}


def _log(msg: str) -> None:
    print(f"[memory-import] {msg}", file=sys.stderr)


def _max_chars() -> int:
    try:
        return max(20_000, int(os.environ.get("AANYA_IMPORT_MAX_CHARS") or 3_000_000))
    except ValueError:
        return 3_000_000


def _keep_raw() -> bool:
    return (os.environ.get("AANYA_IMPORT_KEEP_RAW") or "").strip().lower() in ("1", "true", "yes", "on")


def _provider():
    try:
        from ..config import provider_for_role

        return provider_for_role("utility")
    except Exception:
        from ..config import load_provider

        return load_provider()


def upload_path(import_id: int) -> Path | None:
    folder = store.import_dir(import_id)
    if not folder.is_dir():
        return None
    for p in sorted(folder.iterdir()):
        if p.name.startswith(UPLOAD + "."):
            return p
    return None


def _split(text: str, size: int) -> list[str]:
    """Cut long text at line ends into pieces of about `size` characters."""
    out, cur, used = [], [], 0
    for line in text.splitlines():
        while len(line) > size:
            if cur:
                out.append("\n".join(cur)); cur, used = [], 0
            out.append(line[:size]); line = line[size:]
        if used + len(line) > size and cur:
            out.append("\n".join(cur)); cur, used = [], 0
        cur.append(line); used += len(line) + 1
    if cur:
        out.append("\n".join(cur))
    return [o for o in out if o.strip()]


def plan(docs: list[dict], max_chars: int | None = None) -> tuple[list[list[dict]], int]:
    """Group documents into parts of about _BATCH_CHARS. Stated documents go
    first and always; chats newest first until the budget runs out. Returns
    (parts, chats skipped)."""
    budget = max_chars if max_chars is not None else _max_chars()
    stated, chats = [], []
    for d in docs:
        if d.get("kind") == "stated":
            for piece in _split(d["text"], _STATED_CHARS):
                stated.append({**d, "text": piece})
        else:
            chats.append(d)
    epoch = datetime.fromtimestamp(0, tz=timezone.utc)
    chats.sort(key=lambda d: d.get("at") or epoch, reverse=True)
    parts: list[list[dict]] = [[d] for d in stated]
    used = sum(len(d["text"]) for d in stated)
    cur, cur_chars, skipped = [], 0, 0
    for d in chats:
        n = len(d["text"])
        if used + n > budget:
            skipped += 1
            continue
        used += n
        if cur and cur_chars + n > _BATCH_CHARS:
            parts.append(cur); cur, cur_chars = [], 0
        cur.append(d); cur_chars += n
    if cur:
        parts.append(cur)
    return parts, skipped


def _render(part: list[dict]) -> str:
    from ..memory.redact import redact

    blocks = []
    for i, d in enumerate(part, 1):
        when = d["at"].strftime("%B %Y") if d.get("at") else "date unknown"
        head = f"### Document {i} ({d.get('kind')}; {when})"
        if d.get("title"):
            head += f": {d['title'][:120]}"
        blocks.append(head + "\n" + redact(d["text"]))
    return "\n\n".join(blocks)


def extract(part: list[dict], provider=None) -> list[dict]:
    """Facts from one part: [{type, content, confidence, entities, at, stated}]."""
    from ..memory.consolidate import _parse_json

    provider = provider or _provider()
    response = provider.complete([Message(role="user", content=_render(part))], system=EXTRACT_SYSTEM)
    data = _parse_json(response.content or "")
    facts = data.get("facts") if isinstance(data, dict) else data
    out = []
    for f in (facts or [])[:_MAX_FACTS_PER_PART]:
        if not isinstance(f, dict):
            continue
        content = " ".join(str(f.get("content") or "").split())
        if len(content) < 12 or f.get("type") not in _TYPES:
            continue
        try:
            doc = part[int(f.get("doc") or 1) - 1]
        except (ValueError, TypeError, IndexError):
            doc = part[0]
        stated = doc.get("kind") == "stated"
        try:
            conf = float(f.get("confidence", 0.7))
        except (TypeError, ValueError):
            conf = 0.7
        # Nothing imported is trusted like something told to aanya directly.
        conf = max(0.3, min(0.9 if stated else 0.75, conf))
        ents = [str(e).strip()[:80] for e in (f.get("entities") or []) if str(e).strip()][:4]
        out.append({"type": f["type"], "content": content[:600], "confidence": conf,
                    "entities": ents, "at": doc.get("at"), "stated": stated})
    return out


def _save(fact: dict, import_id: int, origin: str) -> int | None:
    from ..memory.consolidate import _store_fact
    from ..memory.freshness import is_time_sensitive

    new_id, _ = _store_fact(None, fact)
    if new_id is None:
        return None
    store.record_origin(new_id, import_id, origin)
    at = fact.get("at")
    if at is not None and is_time_sensitive(fact["content"]) and datetime.now(timezone.utc) - at > _STALE_AFTER:
        store.expire_now(new_id)
    return new_id


def origin_label(row: dict) -> str:
    if row.get("source") == "other":
        return (row.get("label") or "").strip() or "another assistant"
    return store.SOURCES.get(row.get("source"), "another assistant")


def process_import(import_id: int, *, provider=None) -> dict | None:
    """Run one import to the end. Returns the final row, or None if it was
    deleted while running."""
    row = store.get(import_id)
    if row is None:
        return None
    origin = origin_label(row)
    try:
        path = upload_path(import_id)
        if path is None:
            raise ValueError("The file for this import is gone. Upload it again.")
        store.update(import_id, claim=True, status="processing", stage="reading", error=None,
                     parts_done=0, parts_total=0, found=0, saved=0, recent=[])
        docs = list(parse.read(path))
        chats = sum(1 for d in docs if d.get("kind") == "chat")
        if not docs:
            raise ValueError("There was nothing about you to read in that file.")
        parts, skipped = plan(docs)
        del docs
        store.update(import_id, stage="learning", parts_total=len(parts), conversations=chats, skipped=skipped)
        _log(f"import {import_id} ({origin}): {chats} conversations, {len(parts)} parts, {skipped} skipped")

        provider = provider or _provider()
        done = found = saved = failed = 0
        recent: list[str] = []
        with ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix=f"import-{import_id}") as pool:
            futures = [pool.submit(extract, p, provider) for p in parts]
            for fut in as_completed(futures):
                done += 1
                try:
                    facts = fut.result()
                except Exception as exc:
                    failed += 1
                    facts = []
                    _log(f"import {import_id}: a part failed: {type(exc).__name__}: {str(exc)[:200]}")
                found += len(facts)
                for fact in facts:
                    try:
                        if _save(fact, import_id, origin) is not None:
                            saved += 1
                            recent = ([fact["content"]] + recent)[:4]
                    except Exception as exc:
                        _log(f"import {import_id}: save failed: {type(exc).__name__}: {str(exc)[:200]}")
                if not store.update(import_id, parts_done=done, found=found, saved=saved, recent=recent):
                    for f in futures:      # the row was deleted: the person cancelled
                        f.cancel()
                    _log(f"import {import_id} cancelled")
                    return None
        if failed and failed == len(parts):
            raise RuntimeError("aanya couldn't read any of it just now. Try again in a few minutes.")
        store.update(import_id, finished=True, status="done", stage="")
        if not _keep_raw():
            shutil.rmtree(store.import_dir(import_id), ignore_errors=True)
        _log(f"import {import_id} done: {saved} saved of {found} found")
        return store.get(import_id)
    except Exception as exc:
        _log(f"import {import_id} failed: {type(exc).__name__}: {exc}")
        msg = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else "Something went wrong while reading this. Try again."
        store.update(import_id, finished=True, status="failed", stage="", error=msg[:400])
        return store.get(import_id)


def start_background(import_id: int, user_id=None) -> threading.Thread:
    uid = user_id if user_id is not None else user_scope.current_user_id()

    def run() -> None:
        from .. import busy_marker

        busy_marker.enter()
        try:
            with user_scope.acting_as(uid):
                process_import(import_id)
        finally:
            busy_marker.leave()

    t = threading.Thread(target=run, name=f"memory-import-{import_id}", daemon=True)
    t.start()
    return t


def begin_file(source: str, src: Path, *, filename: str = "", label: str = "", import_id: int | None = None,
               move: bool = False) -> int | None:
    """Register `src` as an import and start the job. With `import_id`, attach
    the file to that waiting import (the one aanya is fetching in her browser)."""
    ext = (Path(filename or src.name).suffix or ".txt").lower()[:8]
    if import_id is None:
        import_id = store.create(source, kind="file", filename=filename or src.name, label=label)
        if import_id is None:
            return None
    else:
        store.update(import_id, filename=filename or src.name, status="processing", stage="queued")
    folder = store.import_dir(import_id)
    folder.mkdir(parents=True, exist_ok=True)
    dst = folder / (UPLOAD + ext)
    if move:
        shutil.move(str(src), dst)
    else:
        shutil.copyfile(src, dst)
    start_background(import_id)
    return import_id


# ── "let aanya get it": the fetch in her browser, and how it stops ──────
# The fetch is a background task that drives her browser. It can run into
# things only the person can do (sign in, a verification code, an email it
# cannot read). It used to keep trying other routes while the import just said
# "waiting". Now there are three ways it ends in the person's hands, each
# setting the import to `needs_you` with one plain sentence the app shows:
#   1. the task says so itself (import_memory action='need_user'), and is
#      stopped on the spot
#   2. the task ends for any reason while the import is still waiting
#   3. it is still waiting after AANYA_IMPORT_FETCH_MAX seconds (default 20
#      min), and the task is stopped
NEEDS_YOU = "needs_you"
_fetches: dict[str, tuple[int, object]] = {}       # task id -> (import id, user id)
_fetch_lock = threading.Lock()
_listening = False


def _fetch_max_seconds() -> float:
    try:
        return max(60.0, float(os.environ.get("AANYA_IMPORT_FETCH_MAX") or 1200))
    except ValueError:
        return 1200.0


def _default_ask(source: str) -> str:
    name = store.SOURCES.get(source, "the other assistant")
    return (f"I couldn't finish getting your {name} export on my own. {name} emails a download link "
            f"when an export is asked for: if you have it, download the zip and drop it here. "
            f"Otherwise check you're signed in to {name} in my browser and try again.")


def block(import_id: int, message: str) -> bool:
    """Hand the import to the person: it needs something only they can do."""
    msg = " ".join((message or "").split())[:400]
    return store.update(import_id, status=NEEDS_YOU, stage="", error=msg)


def _stop_task(task_id: str | None) -> None:
    if not task_id:
        return
    try:
        from ..tasks import runner

        task = runner.registry().get(str(task_id))
        if task is not None and not task.is_terminal():
            task.cancel_event.set()
    except Exception:
        pass


def _settle(task_id: str, *, timed_out: bool = False) -> None:
    """The fetch task ended (or ran out of time). If the import is still
    waiting, nothing came of it: say so instead of leaving it spinning."""
    with _fetch_lock:
        entry = _fetches.pop(str(task_id), None)
    if entry is None:
        return
    import_id, uid = entry
    try:
        with user_scope.acting_as(uid):
            row = store.get(import_id)
            if row is None or row.get("status") != "waiting":
                return
            if timed_out:
                _stop_task(task_id)
            block(import_id, _default_ask(row.get("source") or "other"))
            _log(f"import {import_id}: the fetch {'ran out of time' if timed_out else 'ended'} without an export")
    except Exception as exc:
        _log(f"import {import_id}: settle failed: {type(exc).__name__}: {exc}")


def reap_waiting(row: dict) -> dict:
    """A waiting import whose fetch task no longer exists (the server
    restarted, or the task ended unseen) is handed to the person too."""
    if row.get("status") != "waiting":
        return row
    try:
        from ..tasks import runner

        task = runner.registry().get(str(row.get("task_id") or ""))
    except Exception:
        return row
    if task is not None and not task.is_terminal():
        return row
    with _fetch_lock:
        _fetches.pop(str(row.get("task_id") or ""), None)
    block(row["id"], _default_ask(row.get("source") or "other"))
    return store.get(row["id"]) or row


def _on_task_event(kind: str, task, detail: str = "") -> None:
    if kind in ("done", "failed", "cancelled"):
        tid = str(getattr(task, "id", "") or "")
        if tid in _fetches:
            _settle(tid)


def start_fetch(import_id: int, source: str) -> str:
    """Start (or restart) the browser fetch for an import. Returns the task id."""
    global _listening
    from ..tasks import runner
    from .browser_brief import brief

    if not _listening:
        runner.add_event_listener(_on_task_event)
        _listening = True
    name = store.SOURCES[source]
    store.update(import_id, status="waiting", stage="asking", error=None)
    task = runner.dispatch(title=f"Get your {name} export", request=brief(source, import_id), voice=False)
    tid = str(getattr(task, "id", "") or "")
    store.update(import_id, task_id=tid)
    with _fetch_lock:
        _fetches[tid] = (import_id, user_scope.current_user_id())
    timer = threading.Timer(_fetch_max_seconds(), _settle, args=(tid,), kwargs={"timed_out": True})
    timer.daemon = True
    timer.start()
    return tid


def begin_text(source: str, text: str, *, label: str = "") -> int | None:
    import_id = store.create(source, kind="text", filename="", label=label)
    if import_id is None:
        return None
    folder = store.import_dir(import_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (UPLOAD + ".txt")).write_text(text, encoding="utf-8")
    start_background(import_id)
    return import_id

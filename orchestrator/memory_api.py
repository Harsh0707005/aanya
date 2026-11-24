"""The Memory API: what aanya knows about the signed-in person, so they can see
it, correct it and delete it.

Everything is scoped to the caller (user_scope), the same as the rest of the
memory layer: a person only ever sees or changes their own rows.

    GET    /memory                         counts per section + how many need review
    GET    /memory/items?section=&q=&limit=&offset=
                                           facts; section is about | work |
                                           preferences | review (may be out of date)
    POST   /memory/items        {text, type?}
                                           save a fact the person stated themselves
                                           (type user | feedback; deduped like `remember`)
    PATCH  /memory/items/{id}   {text}     correct a fact (re-embedded; trusted fully)
    POST   /memory/items/{id}/confirm      "still true": trusted fully, check-by clock restarts
    DELETE /memory/items/{id}              forget it, including older wordings
    GET    /memory/places                  websites and apps aanya has a map of
    DELETE /memory/places                  {kind: site|app, name, note?} forget a note or a whole map
    GET    /memory/routines                saved workflows
    DELETE /memory/routines/{id}
    GET    /memory/documents               documents she has read
    DELETE /memory/documents/{id}

Each fact carries where it came from (`source`), when it was last used, and
whether it may be out of date (a time-sensitive fact past its check-by date:
see memory/freshness.py; such facts are no longer recalled until confirmed).
"""

from __future__ import annotations

import re
import sys
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import db, user_scope

router = APIRouter()

# Sections a person understands, mapped onto the stored memory types.
_SECTIONS = {
    "about": {"label": "About you", "types": ("user",)},
    "work": {"label": "Your work and people", "types": ("project", "reference")},
    "preferences": {"label": "How you like things done", "types": ("feedback",)},
}
_ALL_TYPES = tuple(t for s in _SECTIONS.values() for t in s["types"])
_TYPE_SECTION = {t: k for k, s in _SECTIONS.items() for t in s["types"]}

_MAX_LIMIT = 200
_MAX_TEXT = 2000

_DB_DOWN = "Memory isn't available right now. Please try again in a moment."
_NOT_FOUND = "That memory doesn't exist (it may already have been deleted)."


def _connect():
    try:
        return db.connect()
    except Exception as exc:  # noqa: BLE001
        print(f"[memory_api] database unavailable: {exc}", file=sys.stderr)
        return None


def _iso(ts) -> str | None:
    if ts is None:
        return None
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.isoformat()
    return str(ts)


def _source(src: str | None, at, conversation_id: str | None, title: str | None) -> dict:
    """Where a fact came from, in words a person understands."""
    if src is None and at is None:
        # No turn behind it: told to aanya directly (the first-run setup's
        # "what you need" answer, an import) — or, for old rows, saved before
        # sources were kept. Either way it came from the person, not a task.
        return {"kind": "direct", "label": "Something you told aanya directly"}
    src = src or ""
    task_title = src.split(":", 2)[2].strip() if src.count(":") >= 2 else ""
    if src.startswith("task:"):
        return {"kind": "task", "label": f"While working on: {task_title}" if task_title else "While working on a task",
                "at": _iso(at), "conversation_id": conversation_id}
    if src.startswith("schedule:"):
        return {"kind": "scheduled", "label": f"During a scheduled job: {task_title}" if task_title else "During a scheduled job",
                "at": _iso(at)}
    if src.startswith("watcher:"):
        return {"kind": "monitor", "label": f"While watching: {task_title}" if task_title else "While watching something for you",
                "at": _iso(at)}
    if src.startswith("whatsapp"):
        return {"kind": "whatsapp", "label": "From a WhatsApp chat with you", "at": _iso(at)}
    if title:
        return {"kind": "chat", "label": f"From your chat “{title}”", "at": _iso(at),
                "conversation_id": conversation_id}
    return {"kind": "chat", "label": "From a conversation with you", "at": _iso(at),
            "conversation_id": conversation_id}


def _item(row) -> dict:
    (mid, type_, content, created_at, last_used, uses, valid_until, confidence,
     src, src_at, conv_id, conv_title) = row
    now = datetime.now(timezone.utc)
    vu = valid_until
    if vu is not None and vu.tzinfo is None:
        vu = vu.replace(tzinfo=timezone.utc)
    outdated = vu is not None and vu <= now
    return {
        "id": mid,
        "text": content,
        "section": _TYPE_SECTION.get(type_, "work"),
        "kind": type_,
        "created_at": _iso(created_at),
        "last_used_at": _iso(last_used),
        "uses": int(uses or 0),
        "status": "may_be_outdated" if outdated else "current",
        "check_by": _iso(vu),
        "confirmed": (confidence or 0) >= 1.0,
        "source": _source(src, src_at, conv_id, conv_title),
    }


_ITEM_COLS = (
    "m.id, m.type, m.content, m.created_at, m.last_accessed_at, m.access_count, m.valid_until, "
    "m.confidence, e.source, e.created_at, e.conversation_id, c.title"
)
_ITEM_FROM = (
    "FROM memories m "
    "LEFT JOIN exchanges e ON e.id = m.source_exchange_id "
    "LEFT JOIN conversations c ON c.id = e.conversation_id "
)


def _mark_imported(items: list[dict]) -> list[dict]:
    """Memories that came from another assistant say so ("Imported from
    ChatGPT") instead of the generic source. One extra lookup per page."""
    if not items:
        return items
    try:
        from .memory_import import store as import_store

        origins = import_store.origins_for([i["id"] for i in items])
    except Exception:
        return items
    for i in items:
        origin = origins.get(i["id"])
        if origin:
            i["source"] = {"kind": "import", "label": f"Imported from {origin}"}
    # ...and the ones noted from a conversation aanya listened to name it.
    try:
        from .listen import store as listen_store

        heard = listen_store.sources_for_memories([i["id"] for i in items])
    except Exception:
        heard = {}
    for i in items:
        src = heard.get(i["id"])
        if src:
            day = (src.get("started_at") or "")[:10]
            name = src.get("title") or "a conversation"
            i["source"] = {"kind": "listen", "listen_id": src["id"],
                           "label": f"Heard in “{name}”" + (f" on {day}" if day else "")}
    return items


def _fetch_item(cur, memory_id: int) -> dict | None:
    scope_sql, scope_params = user_scope.scope_clause("m.user_id")
    cur.execute(
        f"SELECT {_ITEM_COLS} {_ITEM_FROM} WHERE m.id = %s AND {scope_sql}",
        (memory_id, *scope_params),
    )
    row = cur.fetchone()
    return _mark_imported([_item(row)])[0] if row else None


# ---------------------------------------------------------------- facts


@router.get("/memory")
def memory_summary() -> dict:
    conn = _connect()
    if conn is None:
        raise HTTPException(503, _DB_DOWN)
    try:
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT type, count(*), "
                "count(*) FILTER (WHERE valid_until IS NOT NULL AND valid_until <= now()), "
                "count(*) FILTER (WHERE created_at > now() - interval '7 days') "
                "FROM memories WHERE superseded_by IS NULL AND NOT archived AND type = ANY(%s) "
                f"AND {scope_sql} GROUP BY type",
                (list(_ALL_TYPES), *scope_params),
            )
            rows = cur.fetchall()
            counts = {k: 0 for k in _SECTIONS}
            review = new = 0
            for type_, n, outdated, recent in rows:
                counts[_TYPE_SECTION[type_]] += int(n)
                review += int(outdated)
                new += int(recent)
            places = _count(cur, "site_landmarks") + _count(cur, "app_landmarks")
            routines = _count(cur, "workflows", "status = 'active'")
            documents = _count(cur, "knowledge_docs")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"[memory_api] summary failed: {exc}", file=sys.stderr)
        raise HTTPException(503, _DB_DOWN)
    finally:
        conn.close()
    sections = [{"key": k, "label": s["label"], "count": counts[k]} for k, s in _SECTIONS.items()]
    return {
        "sections": sections,
        "needs_review": review,
        "learned_this_week": new,
        "places": places,
        "routines": routines,
        "documents": documents,
    }


def _count(cur, table: str, extra: str = "") -> int:
    scope_sql, scope_params = user_scope.scope_clause()
    where = f"{scope_sql} AND {extra}" if extra else scope_sql
    try:
        cur.execute(f"SELECT count(*) FROM {table} WHERE {where}", scope_params)
        return int(cur.fetchone()[0])
    except Exception:  # noqa: BLE001 — a missing optional table counts as empty
        cur.connection.rollback()
        return 0


@router.get("/memory/items")
def list_items(section: str = "about", q: str = "", limit: int = 50, offset: int = 0) -> dict:
    limit = max(1, min(int(limit), _MAX_LIMIT))
    offset = max(0, int(offset))
    if section == "review":
        types = _ALL_TYPES
        extra = "AND m.valid_until IS NOT NULL AND m.valid_until <= now() "
    elif section in _SECTIONS:
        types = _SECTIONS[section]["types"]
        extra = ""
    else:
        raise HTTPException(400, "Unknown section.")
    params: list = [list(types)]
    if q.strip():
        extra += "AND m.content ILIKE %s "
        params.append("%" + re.sub(r"([%_\\])", r"\\\1", q.strip()[:200]) + "%")
    scope_sql, scope_params = user_scope.scope_clause("m.user_id")
    where = (
        "WHERE m.superseded_by IS NULL AND NOT m.archived AND m.type = ANY(%s) "
        f"{extra}AND {scope_sql}"
    )
    params.extend(scope_params)
    conn = _connect()
    if conn is None:
        raise HTTPException(503, _DB_DOWN)
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM memories m {where}", params)
            total = int(cur.fetchone()[0])
            cur.execute(
                f"SELECT {_ITEM_COLS} {_ITEM_FROM}{where} ORDER BY m.created_at DESC, m.id DESC LIMIT %s OFFSET %s",
                (*params, limit, offset),
            )
            items = _mark_imported([_item(r) for r in cur.fetchall()])
    except Exception as exc:  # noqa: BLE001
        print(f"[memory_api] list failed: {exc}", file=sys.stderr)
        raise HTTPException(503, _DB_DOWN)
    finally:
        conn.close()
    nxt = offset + len(items)
    return {"items": items, "total": total, "next_offset": nxt if nxt < total else None}


class EditRequest(BaseModel):
    text: str = Field(..., description="The corrected wording.")


class CreateRequest(BaseModel):
    text: str = Field(..., description="The fact, in the person's own words.")
    type: str = Field("user", description="user (about you) or feedback (how you like things done).")


_STATED_TYPES = ("user", "feedback")


@router.post("/memory/items")
def create_item(body: CreateRequest) -> dict:
    """Save a fact the person stated directly (the desktop's first-run setup
    uses this for "what do you want help with"). Goes through the same
    dedup/supersession path as the `remember` tool, so saying it twice
    updates the one memory instead of adding a second."""
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "A memory can't be empty.")
    if len(text) > _MAX_TEXT:
        raise HTTPException(400, f"That's too long for one memory (max {_MAX_TEXT} characters).")
    type_ = (body.type or "user").strip().lower()
    if type_ not in _STATED_TYPES:
        raise HTTPException(400, "type must be user or feedback.")
    from .memory import consolidate

    try:
        memory_id, _ = consolidate._store_fact(None, {"type": type_, "content": text, "confidence": 1.0})
    except Exception as exc:  # noqa: BLE001
        print(f"[memory_api] could not save a stated fact: {exc}", file=sys.stderr)
        raise HTTPException(503, "Couldn't save that right now. Please try again in a moment.")
    if memory_id is None:
        # An exact duplicate of something already known: say so, with the
        # existing row when it can be found, instead of pretending to add one.
        existing = _find_by_text(text)
        if existing is not None:
            return {**existing, "created": False}
        return {"created": False, "id": None, "text": text, "kind": type_}
    item = _get_or_404(memory_id)
    return {**item, "created": True}


def _find_by_text(text: str) -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM memories WHERE content = %s AND superseded_by IS NULL AND NOT archived "
                f"AND {scope_sql} ORDER BY id DESC LIMIT 1",
                (text, *scope_params),
            )
            row = cur.fetchone()
            return _fetch_item(cur, row[0]) if row else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        conn.close()


@router.patch("/memory/items/{memory_id}")
def edit_item(memory_id: int, body: EditRequest) -> dict:
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "A memory can't be empty. Delete it instead.")
    if len(text) > _MAX_TEXT:
        raise HTTPException(400, f"That's too long for one memory (max {_MAX_TEXT} characters).")
    from .memory import store
    from .memory.embeddings import embed

    emb = embed(text)
    if emb is None:
        raise HTTPException(503, "Couldn't save that change right now. Please try again in a moment.")
    if not store.update_memory(memory_id, text, emb, confidence=1.0):
        raise HTTPException(404, _NOT_FOUND)
    return _get_or_404(memory_id)


@router.post("/memory/items/{memory_id}/confirm")
def confirm_item(memory_id: int) -> dict:
    from .memory import store

    if not store.confirm_memory(memory_id):
        raise HTTPException(404, _NOT_FOUND)
    return _get_or_404(memory_id)


@router.delete("/memory/items/{memory_id}")
def delete_item(memory_id: int) -> dict:
    from .memory import store

    if not store.delete_memory(memory_id):
        raise HTTPException(404, _NOT_FOUND)
    return {"deleted": True, "id": memory_id}


def _get_or_404(memory_id: int) -> dict:
    conn = _connect()
    if conn is None:
        raise HTTPException(503, _DB_DOWN)
    try:
        with conn.cursor() as cur:
            item = _fetch_item(cur, memory_id)
    finally:
        conn.close()
    if item is None:
        raise HTTPException(404, _NOT_FOUND)
    return item


# ---------------------------------------------------------------- places


@router.get("/memory/places")
def list_places() -> dict:
    conn = _connect()
    if conn is None:
        raise HTTPException(503, _DB_DOWN)
    out: list[dict] = []
    try:
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            for kind, table, col in (("site", "site_landmarks", "host"), ("app", "app_landmarks", "app")):
                try:
                    cur.execute(
                        f"SELECT {col}, note, kind, last_used_at FROM {table} WHERE {scope_sql} "
                        f"ORDER BY {col}, support_count DESC, last_used_at DESC",
                        scope_params,
                    )
                except Exception:  # noqa: BLE001 — table not created yet
                    conn.rollback()
                    continue
                groups: dict[str, dict] = {}
                for name, note, nkind, last_used in cur.fetchall():
                    g = groups.setdefault(name, {"kind": kind, "name": name, "notes": [], "last_used_at": None})
                    g["notes"].append({"text": note, "kind": nkind})
                    lu = _iso(last_used)
                    if lu and (g["last_used_at"] is None or lu > g["last_used_at"]):
                        g["last_used_at"] = lu
                out.extend(groups.values())
    finally:
        conn.close()
    out.sort(key=lambda g: g["last_used_at"] or "", reverse=True)
    return {"places": out}


class ForgetPlaceRequest(BaseModel):
    kind: str = Field(..., description="site or app")
    name: str = Field(..., description="The website's host or the app's name.")
    note: str | None = Field(None, description="One note to forget; omit to forget the whole map.")


@router.delete("/memory/places")
def forget_place(body: ForgetPlaceRequest) -> dict:
    if body.kind == "site":
        from . import site_memory as mod
    elif body.kind == "app":
        from . import app_memory as mod
    else:
        raise HTTPException(400, "kind must be site or app.")
    removed = mod.forget(body.name, body.note)
    if not removed:
        raise HTTPException(404, "Nothing like that is saved.")
    return {"deleted": int(removed)}


# ---------------------------------------------------------------- routines


@router.get("/memory/routines")
def list_routines() -> dict:
    from .workflows import store as wf

    rows = sorted(wf.all_active(), key=lambda r: (r.get("last_used_at") or r.get("created_at") or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
    return {"routines": [
        {"id": r["id"], "title": r["title"], "description": r["description"],
         "uses": int(r.get("use_count") or 0), "created_at": _iso(r.get("created_at")),
         "last_used_at": _iso(r.get("last_used_at"))}
        for r in rows
    ]}


@router.delete("/memory/routines/{routine_id}")
def delete_routine(routine_id: int) -> dict:
    from .workflows import store as wf

    if not wf.delete(routine_id):
        raise HTTPException(404, "That routine doesn't exist (it may already have been deleted).")
    return {"deleted": True, "id": routine_id}


# ---------------------------------------------------------------- documents


@router.get("/memory/documents")
def list_documents() -> dict:
    from .memory import knowledge

    return {"documents": [
        {"id": d["id"], "title": d["title"], "topic": d.get("topic"), "updated_at": _iso(d.get("updated_at")),
         "size": int(d.get("char_count") or 0)}
        for d in knowledge.list_docs()
    ]}


@router.delete("/memory/documents/{doc_id}")
def delete_document(doc_id: int) -> dict:
    from .memory import knowledge

    if not knowledge.forget_doc(doc_id):
        raise HTTPException(404, "That document doesn't exist (it may already have been deleted).")
    return {"deleted": True, "id": doc_id}


# ---------------------------------------------------------------- graph
#
# The Memory screen's "Map": the people, projects, places and tools aanya knows
# (entities) as dots, and how she has them connected (relations) as lines. A dot
# opens the facts attached to it. Read-only; everything is the caller's own.

_GRAPH_DEFAULT = 220
_GRAPH_MAX = 500
# `merged_into` is added by the memory store on a later path than the base
# schema, so read it through jsonb: a database without the column still works.
_LIVE_ENTITY = "(to_jsonb(e)->>'merged_into') IS NULL"

_KIND_WORDS = (
    ("person", ("person", "people", "human", "contact", "user", "individual", "friend", "family")),
    ("organization", ("org", "company", "business", "team", "institution", "university", "school", "client",
                      "employer", "agency", "bank")),
    ("project", ("project", "product", "app", "repo", "codebase", "feature", "initiative", "work")),
    ("tool", ("tool", "service", "software", "platform", "api", "library", "framework", "technology", "system",
              "integration", "model", "website", "site", "server", "account", "device")),
    ("place", ("place", "location", "city", "country", "address", "venue", "region")),
)


def _kind(raw: str | None) -> str:
    """The stored type is free text from the extractor; fold it into the few
    groups a legend can show."""
    t = (raw or "").strip().lower()
    for kind, words in _KIND_WORDS:
        if any(w in t for w in words):
            return kind
    return "other"


def _short(text: str | None, n: int = 220) -> str:
    s = " ".join((text or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


@router.get("/memory/graph")
def memory_graph(q: str = "", limit: int = _GRAPH_DEFAULT, offset: int = 0,
                 around: int | None = None, have: str = "") -> dict:
    """Nodes (entities) and edges (relations) for the map, a piece at a time.

    The map never asks for everything: it starts with a small first page and
    grows only where the person looks.

    - no `q`, no `around`: the most connected and most written-about entities,
      `limit` of them from `offset` ("Show more" asks for the next page);
    - `q`: entities whose name or other name matches, plus the entities
      directly connected to them;
    - `around`: that entity and the entities directly connected to it (opening
      up one dot).

    `have` is the comma-separated ids already on the map: edges between the new
    nodes and those are returned too, and nodes already there are not sent again.
    """
    limit = max(5, min(int(limit), _GRAPH_MAX))
    offset = max(0, int(offset))
    have_ids: list[int] = []
    for part in (have or "").split(",")[:800]:
        part = part.strip()
        if part.isdigit():
            have_ids.append(int(part))
    scope_sql, scope_params = user_scope.scope_clause("e.user_id")
    order = "ORDER BY (COALESCE(f.n,0) + 2 * COALESCE(d.n,0)) DESC, e.id "
    conn = _connect()
    if conn is None:
        raise HTTPException(503, _DB_DOWN)
    matched: list[int] = []
    more = False
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM entities e WHERE {_LIVE_ENTITY} AND {scope_sql}", scope_params)
            total = int(cur.fetchone()[0])
            base = f"""
                SELECT e.id, e.name, e.type, e.summary,
                       COALESCE(f.n, 0) AS facts,
                       COALESCE(d.n, 0) AS links
                FROM entities e
                LEFT JOIN (
                    SELECT me.entity_id, count(*) AS n
                    FROM memory_entities me JOIN memories m ON m.id = me.memory_id
                    WHERE m.superseded_by IS NULL AND NOT m.archived
                    GROUP BY me.entity_id
                ) f ON f.entity_id = e.id
                LEFT JOIN (
                    SELECT x.id, count(*) AS n FROM (
                        SELECT from_entity_id AS id FROM relations
                        UNION ALL SELECT to_entity_id FROM relations
                    ) x GROUP BY x.id
                ) d ON d.id = e.id
                WHERE {_LIVE_ENTITY} AND {scope_sql}
            """

            def neighbours_of(ids: list[int], room: int) -> list:
                if not ids or room <= 0:
                    return []
                cur.execute(
                    "SELECT DISTINCT CASE WHEN from_entity_id = ANY(%s) THEN to_entity_id ELSE from_entity_id END "
                    "FROM relations WHERE from_entity_id = ANY(%s) OR to_entity_id = ANY(%s)",
                    (ids, ids, ids),
                )
                near = [r[0] for r in cur.fetchall() if r[0] not in ids]
                if not near:
                    return []
                # One more than asked for, to know whether anything was left out.
                cur.execute(base + " AND e.id = ANY(%s) " + order + "LIMIT %s", (*scope_params, near, room + 1))
                return cur.fetchall()

            needle = q.strip()[:120]
            if around is not None:
                cur.execute(base + " AND e.id = %s", (*scope_params, int(around)))
                rows = cur.fetchall()
                if not rows:
                    raise HTTPException(404, "That isn't in aanya's memory any more.")
                matched = [rows[0][0]]
                near_rows = neighbours_of(matched, limit)
                more = len(near_rows) > limit
                rows += near_rows[:limit]
            elif needle:
                like = "%" + re.sub(r"([%_\\])", r"\\\1", needle) + "%"
                cur.execute(
                    base + " AND (e.name ILIKE %s OR EXISTS (SELECT 1 FROM entity_aliases a "
                    "WHERE a.entity_id = e.id AND a.alias ILIKE %s)) " + order + "LIMIT %s",
                    (*scope_params, like, like, max(5, limit // 4)),
                )
                rows = cur.fetchall()
                matched = [r[0] for r in rows]
                room = max(0, limit - len(rows))
                near_rows = neighbours_of(matched, room)
                more = len(near_rows) > room
                rows += near_rows[:room]
            else:
                cur.execute(
                    base + " AND (COALESCE(f.n,0) > 0 OR COALESCE(d.n,0) > 0) " + order + "LIMIT %s OFFSET %s",
                    (*scope_params, limit + 1, offset),
                )
                rows = cur.fetchall()
                more = len(rows) > limit
                rows = rows[:limit]
            already = set(have_ids)
            new_rows = [r for r in rows if r[0] not in already]
            new_ids = [r[0] for r in new_rows]
            edges: list[dict] = []
            if new_ids:
                every = list(set(new_ids) | already)
                cur.execute(
                    "SELECT from_entity_id, to_entity_id, kind FROM relations "
                    "WHERE from_entity_id = ANY(%s) AND to_entity_id = ANY(%s) AND from_entity_id <> to_entity_id "
                    "AND (from_entity_id = ANY(%s) OR to_entity_id = ANY(%s))",
                    (every, every, new_ids, new_ids),
                )
                seen: dict[tuple[int, int], dict] = {}
                for a, b, kind in cur.fetchall():
                    key = (min(a, b), max(a, b))
                    label = (kind or "related_to").replace("_", " ").strip()
                    if key in seen:
                        if label not in seen[key]["labels"] and len(seen[key]["labels"]) < 3:
                            seen[key]["labels"].append(label)
                    else:
                        seen[key] = {"source": a, "target": b, "labels": [label]}
                edges = list(seen.values())
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"[memory_api] graph failed: {exc}", file=sys.stderr)
        raise HTTPException(503, _DB_DOWN)
    finally:
        conn.close()
    hit = set(matched) if (needle or around is not None) else set()
    nodes = [
        {"id": r[0], "name": r[1], "kind": _kind(r[2]), "type": r[2] or "", "summary": _short(r[3]),
         "facts": int(r[4]), "links": int(r[5]), "match": bool(needle) and r[0] in hit}
        for r in new_rows
    ]
    return {"nodes": nodes, "edges": edges, "total": total, "shown": len(nodes), "query": needle,
            "more": more, "next_offset": offset + limit if (more and not needle and around is None) else None}


@router.get("/memory/graph/node/{entity_id}")
def memory_graph_node(entity_id: int) -> dict:
    """One dot: what it is, its other names, the facts attached to it and what
    it is connected to."""
    scope_sql, scope_params = user_scope.scope_clause("e.user_id")
    m_scope, m_params = user_scope.scope_clause("m.user_id")
    conn = _connect()
    if conn is None:
        raise HTTPException(503, _DB_DOWN)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT e.id, e.name, e.type, e.summary FROM entities e "
                f"WHERE e.id = %s AND {_LIVE_ENTITY} AND {scope_sql}",
                (entity_id, *scope_params),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(404, "That isn't in aanya's memory any more.")
            cur.execute("SELECT alias FROM entity_aliases WHERE entity_id = %s ORDER BY alias LIMIT 12", (entity_id,))
            aliases = [a[0] for a in cur.fetchall() if a[0] and a[0].lower() != (row[1] or "").lower()]
            cur.execute(
                f"SELECT {_ITEM_COLS} {_ITEM_FROM} JOIN memory_entities me ON me.memory_id = m.id "
                f"WHERE me.entity_id = %s AND m.superseded_by IS NULL AND NOT m.archived AND {m_scope} "
                "ORDER BY m.created_at DESC, m.id DESC LIMIT 40",
                (entity_id, *m_params),
            )
            facts = _mark_imported([_item(r) for r in cur.fetchall()])
            cur.execute(
                f"""
                SELECT e.id, e.name, e.type, r.kind, (r.from_entity_id = %s) AS outgoing
                FROM relations r
                JOIN entities e ON e.id = CASE WHEN r.from_entity_id = %s THEN r.to_entity_id ELSE r.from_entity_id END
                WHERE (r.from_entity_id = %s OR r.to_entity_id = %s) AND e.id <> %s
                  AND {_LIVE_ENTITY} AND {scope_sql}
                ORDER BY e.name LIMIT 60
                """,
                (entity_id, entity_id, entity_id, entity_id, entity_id, *scope_params),
            )
            links = [
                {"id": r[0], "name": r[1], "kind": _kind(r[2]),
                 "label": (r[3] or "related_to").replace("_", " "), "outgoing": bool(r[4])}
                for r in cur.fetchall()
            ]
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"[memory_api] graph node failed: {exc}", file=sys.stderr)
        raise HTTPException(503, _DB_DOWN)
    finally:
        conn.close()
    return {
        "id": row[0], "name": row[1], "kind": _kind(row[2]), "type": row[2] or "",
        "summary": " ".join((row[3] or "").split()), "aliases": aliases, "facts": facts, "links": links,
    }

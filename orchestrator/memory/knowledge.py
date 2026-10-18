"""A retrievable knowledge corpus — the tier between one-line memories and
inert files.

The problem this solves: a deep research task produces a long, structured
document (hundreds of KB). The `memories` table holds atomic one-line facts, so
that knowledge can't live there; written to a file, nothing retrieves it, so
"learn X" really meant "save a filepath aanya must re-read by hand". There was
no middle tier.

This is that tier: a document is chunked by its own headings, each chunk is
embedded (pgvector) AND full-text indexed, and at question time the few chunks
that bear on the request are pulled back and injected into context — the exact
machinery `memory/retrieval.py` already uses for memories, applied to
documents. The human-readable file stays as the deliverable; the chunks make it
recallable.

Design, matching the rest of this package:
  * SIDE table for vectors, conditional on the pgvector extension — without it
    `vector_available()` is False and retrieval falls back to full-text only,
    never an error.
  * Self-migrating schema, best-effort everywhere (a DB outage degrades to
    no-op / empty, never crashes the caller), per-user scoped.
  * Retrieval is HYBRID (semantic ANN + Postgres full-text) fused by reciprocal
    rank — the same shape as memory retrieval, which is what a frontier RAG
    system does; a keyword a query names exactly still wins even when the
    embedding is lukewarm, and vice versa.
  * state_sync never copies these tables (its table list is explicit), so the
    EC2 server with no pgvector is unaffected.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import threading

try:
    import psycopg
except Exception:  # pragma: no cover
    psycopg = None

from .. import db, user_scope
from .embeddings import embed, embed_many

_VECTOR_DIM = 1536
_SCHEMA_LOCK_KEY = 727003  # distinct from store's 727001 / backfill 727002
_BACKFILL_LOCK_KEY = 727004

# Chunking targets. A chunk is one coherent slice of a document — big enough to
# carry a real idea (not a sentence), small enough that several fit a budget.
# ~3200 chars ≈ 800 tokens. A section longer than the hard cap is split on
# paragraph boundaries with a little overlap so a thought isn't cut clean in
# half between two chunks.
_CHUNK_TARGET_CHARS = 3200
_CHUNK_HARD_CHARS = 4800
_CHUNK_OVERLAP_CHARS = 240
_MIN_CHUNK_CHARS = 80

_schema_ready = False
_schema_lock = threading.Lock()
_backfill_done = False


# ─────────────────────────── schema ───────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge_docs (
    id          SERIAL PRIMARY KEY,
    title       TEXT NOT NULL,
    topic       TEXT,
    source_path TEXT,
    origin      TEXT,
    content_hash TEXT NOT NULL,
    char_count  INTEGER NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS knowledge_chunks (
    id         SERIAL PRIMARY KEY,
    doc_id     INTEGER NOT NULL REFERENCES knowledge_docs(id) ON DELETE CASCADE,
    ord        INTEGER NOT NULL,
    heading    TEXT,
    body       TEXT NOT NULL,
    char_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    fts        tsvector GENERATED ALWAYS AS (
                   to_tsvector('english', coalesce(heading,'') || ' ' || body)
               ) STORED
);
CREATE INDEX IF NOT EXISTS knowledge_chunks_doc_idx ON knowledge_chunks(doc_id);
CREATE INDEX IF NOT EXISTS knowledge_chunks_fts_idx ON knowledge_chunks USING gin(fts);
"""

_VECTOR_SCHEMA = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        CREATE TABLE IF NOT EXISTS knowledge_chunk_vectors (
            chunk_id INTEGER PRIMARY KEY REFERENCES knowledge_chunks(id) ON DELETE CASCADE,
            embedding vector(1536) NOT NULL
        );
    END IF;
END
$$;
"""


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
        _ensure_schema(conn)
        return conn
    except Exception as exc:
        print(f"[orchestrator] warning: knowledge store unavailable: {exc}", file=sys.stderr)
        return None


def _ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
            cur.execute(_SCHEMA)
            cur.execute(_VECTOR_SCHEMA)
            for table in ("knowledge_docs", "knowledge_chunks"):
                user_scope.add_user_id_column(cur, table)
        conn.commit()
        _schema_ready = True


def vector_available() -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname='vector') "
                "AND to_regclass('knowledge_chunk_vectors') IS NOT NULL"
            )
            return bool(cur.fetchone()[0])
    except Exception:
        return False
    finally:
        conn.close()


def _vec_literal(embedding) -> str | None:
    if not embedding:
        return None
    try:
        return "[" + ",".join(repr(float(x)) for x in embedding) + "]"
    except Exception:
        return None


# ─────────────────────────── chunking ───────────────────────────

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")


def _split_sections(text: str) -> list[tuple[str, str]]:
    """(heading-breadcrumb, body) for each markdown section, in order. A
    heading path is kept as a breadcrumb ('Auth › Session › JWT') so a chunk
    embeds and reads WITH the context of where it sits — the single biggest
    lever on retrieval precision for structured docs."""
    sections: list[tuple[str, str]] = []
    stack: list[tuple[int, str]] = []  # (level, text)
    buf: list[str] = []

    def crumb() -> str:
        return " › ".join(t for _, t in stack)

    def flush():
        body = "\n".join(buf).strip()
        if body:
            sections.append((crumb(), body))
        buf.clear()

    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            buf.append(line)
            continue
        m = None if in_fence else _HEADING_RE.match(line)
        if m:
            flush()
            level = len(m.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, m.group(2)))
        else:
            buf.append(line)
    flush()
    return sections


def _pack(heading: str, body: str) -> list[tuple[str, str]]:
    """Split one section's body into chunk-sized pieces on paragraph
    boundaries, with a little overlap, only when it exceeds the hard cap."""
    if len(body) <= _CHUNK_HARD_CHARS:
        return [(heading, body)]
    paras = re.split(r"\n\s*\n", body)
    out: list[tuple[str, str]] = []
    cur = ""
    for p in paras:
        if cur and len(cur) + len(p) + 2 > _CHUNK_TARGET_CHARS:
            out.append((heading, cur.strip()))
            tail = cur[-_CHUNK_OVERLAP_CHARS:]
            cur = (tail + "\n\n" + p) if len(p) < _CHUNK_TARGET_CHARS else p
        else:
            cur = (cur + "\n\n" + p) if cur else p
        while len(cur) > _CHUNK_HARD_CHARS:  # a single huge paragraph
            out.append((heading, cur[:_CHUNK_HARD_CHARS]))
            cur = cur[_CHUNK_HARD_CHARS - _CHUNK_OVERLAP_CHARS:]
    if cur.strip():
        out.append((heading, cur.strip()))
    return out


def chunk_document(title: str, text: str) -> list[tuple[str, str]]:
    """(heading, body) chunks for a document. Adjacent small sections are
    merged up to the target size so a chunk is a real idea, not a stray line."""
    pieces: list[tuple[str, str]] = []
    for heading, body in _split_sections(text):
        pieces.extend(_pack(heading, body))
    merged: list[tuple[str, str]] = []
    for heading, body in pieces:
        if len(body) < _MIN_CHUNK_CHARS and merged:
            continue
        if (merged and merged[-1][0] == heading
                and len(merged[-1][1]) + len(body) + 2 <= _CHUNK_TARGET_CHARS):
            merged[-1] = (heading, merged[-1][1] + "\n\n" + body)
        else:
            merged.append((heading, body))
    # The breadcrumb (already rooted at the document's own H1) is part of what
    # gets embedded, so a chunk carries its location in the document into the
    # vector space. Fall back to the title for a doc with no headings.
    return [((h or title), b) for h, b in merged]


# ─────────────────────────── ingest ───────────────────────────

def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()


def ingest_document(
    title: str,
    text: str,
    *,
    topic: str | None = None,
    source_path: str | None = None,
    origin: str | None = None,
) -> dict:
    """Chunk, embed and store a document so it becomes retrievable. Idempotent
    on (user, title): unchanged text is a no-op; changed text replaces the old
    chunks. Returns {ok, doc_id, chunks, unchanged} — best-effort, never raises."""
    title = (title or "").strip()[:300]
    text = (text or "").strip()
    if not title or len(text) < _MIN_CHUNK_CHARS:
        return {"ok": False, "error": "need a title and some content"}
    conn = _connect()
    if conn is None:
        return {"ok": False, "error": "knowledge store unavailable"}
    uid = user_scope.effective_user_id()
    content_hash = _hash(text)
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause("user_id")
            cur.execute(
                f"SELECT id, content_hash FROM knowledge_docs "
                f"WHERE lower(title)=lower(%s) AND {scope_sql} LIMIT 1",
                (title, *scope_params),
            )
            row = cur.fetchone()
            if row and row[1] == content_hash:
                conn.commit()
                return {"ok": True, "doc_id": row[0], "chunks": 0, "unchanged": True}
            if row:
                doc_id = row[0]
                cur.execute("DELETE FROM knowledge_chunks WHERE doc_id=%s", (doc_id,))
                cur.execute(
                    "UPDATE knowledge_docs SET topic=%s, source_path=%s, origin=%s, "
                    "content_hash=%s, char_count=%s, updated_at=now() WHERE id=%s",
                    (topic, source_path, origin, content_hash, len(text), doc_id),
                )
            else:
                cur.execute(
                    "INSERT INTO knowledge_docs (user_id, title, topic, source_path, origin, "
                    "content_hash, char_count) VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (uid, title, topic, source_path, origin, content_hash, len(text)),
                )
                doc_id = cur.fetchone()[0]

            chunks = chunk_document(title, text)
            chunk_ids: list[int] = []
            for ord_, (heading, body) in enumerate(chunks):
                cur.execute(
                    "INSERT INTO knowledge_chunks (doc_id, user_id, ord, heading, body, char_count) "
                    "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                    (doc_id, uid, ord_, heading, body, len(body)),
                )
                chunk_ids.append(cur.fetchone()[0])
            conn.commit()
    except Exception as exc:
        print(f"[orchestrator] warning: knowledge ingest failed: {exc}", file=sys.stderr)
        return {"ok": False, "error": str(exc)}
    finally:
        conn.close()

    _embed_chunks(doc_id)
    return {"ok": True, "doc_id": doc_id, "chunks": len(chunk_ids), "unchanged": False}


def _embed_chunks(doc_id: int) -> None:
    """Embed a doc's chunks and fill the vector side table (best-effort). The
    embedded text is heading-breadcrumb + body, so location informs the vector."""
    if not vector_available():
        return
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT c.id, c.heading, c.body FROM knowledge_chunks c "
                "LEFT JOIN knowledge_chunk_vectors v ON v.chunk_id=c.id "
                "WHERE c.doc_id=%s AND v.chunk_id IS NULL ORDER BY c.ord",
                (doc_id,),
            )
            rows = cur.fetchall()
        if not rows:
            return
        texts = [f"{h}\n\n{b}" if h else b for _, h, b in rows]
        vecs = embed_many(texts)
        if not vecs:
            return
        with conn.cursor() as cur:
            for (cid, _, _), vec in zip(rows, vecs):
                lit = _vec_literal(vec)
                if lit is None:
                    continue
                cur.execute(
                    "INSERT INTO knowledge_chunk_vectors (chunk_id, embedding) VALUES (%s,%s::vector) "
                    "ON CONFLICT (chunk_id) DO UPDATE SET embedding=EXCLUDED.embedding",
                    (cid, lit),
                )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS knowledge_chunk_vectors_hnsw_idx "
                "ON knowledge_chunk_vectors USING hnsw (embedding vector_cosine_ops)"
            )
        conn.commit()
    except Exception as exc:
        print(f"[orchestrator] warning: knowledge embed failed: {exc}", file=sys.stderr)
    finally:
        conn.close()


# ─────────────────────────── retrieval ───────────────────────────

_RRF_K = 60            # reciprocal-rank-fusion constant (standard ≈ 60)
_SEM_CANDIDATES = 24
_FTS_CANDIDATES = 24
_SEM_FLOOR = 0.28      # a chunk must clear this cosine to count as a semantic hit
_DEFAULT_MAX_CHARS = 7200  # ~1800 tokens of injected knowledge


def _semantic(cur, q_emb, scope_sql, scope_params) -> list[tuple[int, float]]:
    lit = _vec_literal(q_emb)
    if lit is None or not vector_available():
        return []
    cur.execute(
        f"SELECT c.id, 1-(v.embedding <=> %s::vector) AS cosine "
        f"FROM knowledge_chunk_vectors v JOIN knowledge_chunks c ON c.id=v.chunk_id "
        f"WHERE {scope_sql} ORDER BY v.embedding <=> %s::vector LIMIT %s",
        (lit, *scope_params, lit, _SEM_CANDIDATES),
    )
    return [(r[0], float(r[1])) for r in cur.fetchall()]


def _lexical(cur, query, scope_sql, scope_params) -> list[int]:
    cur.execute(
        f"SELECT c.id FROM knowledge_chunks c "
        f"WHERE c.fts @@ websearch_to_tsquery('english', %s) AND {scope_sql} "
        f"ORDER BY ts_rank(c.fts, websearch_to_tsquery('english', %s)) DESC LIMIT %s",
        (query, *scope_params, query, _FTS_CANDIDATES),
    )
    return [r[0] for r in cur.fetchall()]


def search(query: str, limit: int = 6, q_emb=None) -> list[dict]:
    """Hybrid search: semantic ANN + full-text, fused by reciprocal rank.
    Returns chunk dicts (id, doc_id, title, heading, body, source_path, score),
    best first. Empty on any failure."""
    query = (query or "").strip()
    if not query:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        if q_emb is None:
            q_emb = embed(query)
        scope_sql, scope_params = user_scope.scope_clause("c.user_id")
        with conn.cursor() as cur:
            sem = _semantic(cur, q_emb, scope_sql, scope_params)
            sem = [(cid, cos) for cid, cos in sem if cos >= _SEM_FLOOR]
            lex = _lexical(cur, query, scope_sql, scope_params)
            # Reciprocal-rank fusion of the two ranked lists.
            fused: dict[int, float] = {}
            for rank, (cid, _) in enumerate(sem):
                fused[cid] = fused.get(cid, 0.0) + 1.0 / (_RRF_K + rank)
            for rank, cid in enumerate(lex):
                fused[cid] = fused.get(cid, 0.0) + 1.0 / (_RRF_K + rank)
            if not fused:
                return []
            top = sorted(fused, key=fused.get, reverse=True)[: max(1, limit)]
            cur.execute(
                "SELECT c.id, c.doc_id, d.title, c.heading, c.body, d.source_path "
                "FROM knowledge_chunks c JOIN knowledge_docs d ON d.id=c.doc_id "
                "WHERE c.id = ANY(%s)",
                (top,),
            )
            by_id = {r[0]: r for r in cur.fetchall()}
        conn.commit()
        out = []
        for cid in top:
            r = by_id.get(cid)
            if not r:
                continue
            out.append({
                "id": r[0], "doc_id": r[1], "title": r[2], "heading": r[3],
                "body": r[4], "source_path": r[5], "score": fused[cid],
            })
        return out
    except Exception as exc:
        print(f"[orchestrator] warning: knowledge search failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def has_corpus() -> bool:
    """Whether the caller has any knowledge stored — a cheap guard so a user
    with no corpus pays nothing per turn."""
    conn = _connect()
    if conn is None:
        return False
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(f"SELECT EXISTS (SELECT 1 FROM knowledge_docs WHERE {scope_sql})", scope_params)
            return bool(cur.fetchone()[0])
    except Exception:
        return False
    finally:
        conn.close()


def relevant_knowledge(query: str, max_chars: int = _DEFAULT_MAX_CHARS) -> str:
    """A token-budgeted block of the stored knowledge that bears on this query,
    for the system prompt. Each excerpt names its document and section and
    where the full document lives, so aanya can read more when it needs to.
    Empty string when there's nothing — always safe to append."""
    if not (query or "").strip() or not has_corpus():
        return ""
    hits = search(query, limit=6)
    if not hits:
        return ""
    parts: list[str] = []
    used = 0
    for h in hits:
        where = h["heading"] or h["title"]
        body = h["body"].strip()
        remaining = max_chars - used
        if remaining < 400:
            break
        if len(body) > remaining:
            body = body[: remaining - 1].rsplit("\n", 1)[0] + "…"
        src = f"\n(full document: {h['source_path']})" if h.get("source_path") else ""
        parts.append(f"▸ {where}\n{body}{src}")
        used += len(body) + len(where) + 8
    if not parts:
        return ""
    return (
        "From your own knowledge base (things you researched and saved before). "
        "Treat these as reference you already learned; use them directly instead "
        "of re-researching, and open the full document only if you need more than "
        "the excerpt:\n\n" + "\n\n".join(parts)
    )


def list_docs() -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("d.user_id")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT d.id, d.title, d.topic, d.source_path, d.char_count, d.updated_at, "
                "(SELECT count(*) FROM knowledge_chunks c WHERE c.doc_id=d.id) "
                f"FROM knowledge_docs d WHERE {scope_sql} ORDER BY d.updated_at DESC",
                scope_params,
            )
            return [
                {"id": r[0], "title": r[1], "topic": r[2], "source_path": r[3],
                 "char_count": r[4], "updated_at": r[5], "chunks": r[6]}
                for r in cur.fetchall()
            ]
    except Exception:
        return []
    finally:
        conn.close()


def forget_doc(doc_id: int) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM knowledge_docs WHERE id=%s AND {scope_sql}",
                (doc_id, *scope_params),
            )
            deleted = cur.rowcount
        conn.commit()
        return deleted > 0
    except Exception:
        return False
    finally:
        conn.close()

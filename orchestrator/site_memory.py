"""aanya's persistent mental map of the websites she uses.

The goal: crawl a site once, and thereafter walk in already knowing the
layout — which URL opens which page, how to reach a thing, the reliable way
to read its content, the gotchas. So a repeat visit goes straight to the
right place instead of re-crawling from scratch every time (the exact
complaint that motivated this: reading a LinkedIn thread re-navigated,
re-snapshotted, and re-derived the DOM selectors on every single task).

Design, matching the rest of this project:
  - Durable Postgres, self-migrating, best-effort (a missing/unreachable DB
    degrades to empty/no-op, never crashes the main flow — same contract as
    schedules/store.py, memory/store.py, projects.py).
  - Keyed by HOST (``www.linkedin.com``), because retrieval must be
    deterministic: when aanya is about to work a site, she gets EVERY landmark
    for that host, not a fuzzy cosine match that might miss the one selector
    she needs. This host-keyed recall is the whole reason this is separate
    from the semantic ``memories`` store.
  - Two ways landmarks get in: aanya saves them deliberately via the
    ``site_note`` tool the moment she learns where something is (a URL that
    works, a path, a selector, a gotcha), AND every successful
    ``browser_navigate`` auto-records the page it landed on — so the sitemap
    of "pages that exist and load" builds itself as she browses.
  - Reinforced like tool-lessons: re-learning the same landmark bumps its
    support and recency instead of duplicating it, so the map self-cleans
    toward what actually gets used.

Nothing here is specific to any one site — LinkedIn is only the motivating
example; the mechanism is generic over any host.
"""

from __future__ import annotations

import re

import sys
import threading
import urllib.parse

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

import os

from . import db
from . import deployment, shared_knowledge, user_scope

# Landmark kinds — a small, open vocabulary. Purely descriptive (rendered as a
# tag in the map); nothing branches on the value, so an unknown kind is fine.
KINDS = ("page", "path", "selector", "action", "api", "gotcha", "note")

# Cap what we inject so a heavily-used site can't flood the prompt. Ordered by
# support then recency, so the cap keeps the most-proven landmarks.
_RECALL_CAP = 24

_SCHEMA = """
CREATE TABLE IF NOT EXISTS site_landmarks (
    id SERIAL PRIMARY KEY,
    host TEXT NOT NULL,
    note TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'note',
    source TEXT NOT NULL DEFAULT 'agent',
    support_count INTEGER NOT NULL DEFAULT 1,
    last_used_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS site_landmarks_host_idx ON site_landmarks (host);
"""

# A UNIQUE table-constraint can't use an expression, so the case-insensitive
# uniqueness lives in a dedicated index; the ON CONFLICT targets it. Dev only:
# production replaces it with a per-user index (shared_knowledge.
# production_schema), and re-creating this one there fails on rows two users
# legitimately share.
_DEV_UNIQUE = (
    "CREATE UNIQUE INDEX IF NOT EXISTS site_landmarks_uniq_idx "
    "ON site_landmarks (host, kind, lower(note))"
)


# Shared with every other self-migrating module in this project on purpose:
# schema DDL is rare and fast, so one process-wide mutex + one advisory-lock
# key for it is simpler than a lock per table set (see memory/store.py for the
# full deadlock incident this pattern fixes).
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
    except Exception as exc:
        print(f"[site_memory] warning: store unavailable: {exc}", file=sys.stderr)
        return None
    global _schema_ready
    if not _schema_ready:
        with _schema_lock:
            if not _schema_ready:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                        cur.execute(_SCHEMA)
                        if not deployment.is_production():
                            cur.execute(_DEV_UNIQUE)
                        # Per-user scoping foundation — see
                        # orchestrator/user_scope.py. Schema-only for now:
                        # landmarks are typically written from a dispatched
                        # worker thread that doesn't yet carry
                        # request-scoped user identity, and a host's map is
                        # arguably shared know-how rather than private data
                        # — deferred rather than wired without a clear win.
                        user_scope.add_user_id_column(cur, "site_landmarks")
                        if deployment.is_production():
                            # Global tier columns + per-user uniqueness; see
                            # shared_knowledge.production_schema.
                            shared_knowledge.production_schema(cur, "site_landmarks")
                    conn.commit()
                    _schema_ready = True
                except Exception as exc:
                    print(f"[site_memory] warning: schema init failed: {exc}", file=sys.stderr)
                    try:
                        conn.rollback()
                    except Exception:
                        pass
    return conn


# ---------------------------------------------------------------------------
# Host normalization
# ---------------------------------------------------------------------------


def host_of(url_or_host: str) -> str:
    """The canonical host key for a URL or bare host. Lowercased; scheme,
    path, port and credentials stripped. ``www`` is DELIBERATELY kept — many
    sites (linkedin.com) only answer on the www host, so collapsing it would
    map two different real origins together.

    A bare host ('linkedin.com') passes through; a full URL is parsed.
    """
    s = (url_or_host or "").strip().lower()
    if not s:
        return ""
    if "://" not in s:
        # Bare host (maybe with a path): take the first path-less token.
        s = "https://" + s
    netloc = urllib.parse.urlparse(s).netloc
    # strip any user:pass@ and :port
    netloc = netloc.rsplit("@", 1)[-1].split(":", 1)[0]
    return netloc


def _path_of(url: str) -> str:
    """Path (+ trailing slash normalized) of a full URL, for auto-recording a
    visited page as a compact landmark. Query/fragment dropped — they're
    per-visit noise, not part of the map."""
    try:
        p = urllib.parse.urlparse((url or "").strip())
        path = p.path or "/"
        if len(path) > 1:
            path = path.rstrip("/") or "/"
        return path
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------


def add(host: str, note: str, *, kind: str = "note", source: str = "agent") -> bool:
    """Save (or reinforce) one landmark for a host. Re-adding the same note
    for the same host+kind bumps its support and recency instead of
    duplicating — so the map converges on what's real and used. Returns True
    on a successful write, False if the store was unavailable."""
    h = host_of(host)
    n = (note or "").strip()
    k = (kind or "note").strip().lower() or "note"
    if not h or not n:
        return False
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            if deployment.is_production():
                # Multi-user: the row belongs to THIS user (the legacy insert
                # left user_id NULL = the owner's scope, so a second user's
                # notes landed in the owner's map), and uniqueness is
                # per-user (shared_knowledge.production_schema).
                cur.execute(
                    "INSERT INTO site_landmarks (host, note, kind, source, user_id) VALUES (%s, %s, %s, %s, %s) "
                    f"ON CONFLICT {shared_knowledge.conflict_target('site_landmarks')} DO UPDATE SET "
                    "support_count = site_landmarks.support_count + 1, last_used_at = now()",
                    (h, n, k, (source or "agent"), user_scope.stamp_user_id()),
                )
            else:
                cur.execute(
                    "INSERT INTO site_landmarks (host, note, kind, source) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (host, kind, lower(note)) DO UPDATE SET "
                    "support_count = site_landmarks.support_count + 1, last_used_at = now()",
                    (h, n, k, (source or "agent")),
                )
        conn.commit()
        if deployment.is_production():
            shared_knowledge.submit("site_landmarks", h, n, k)
        return True
    except Exception as exc:
        print(f"[site_memory] warning: add failed: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def note_visit(url: str) -> None:
    """Auto-record that a page was reached. Best-effort and silent: this fires
    from every browser_navigate, so it must never raise or slow anything.
    Only the path is kept (a landmark like 'page: /messaging/'), deduped by
    the same upsert as add()."""
    h = host_of(url)
    path = _path_of(url)
    if not h or not path:
        return
    add(h, f"{path}", kind="page", source="visit")


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


def recall(host: str, *, cap: int = _RECALL_CAP) -> list[dict]:
    """Every landmark for a host, most-reinforced-then-most-recent first,
    capped. Empty list when nothing is known or the store is down."""
    h = host_of(host)
    if not h:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT kind, note, support_count FROM site_landmarks "
                f"WHERE host = %s AND {scope_sql} "
                "ORDER BY support_count DESC, last_used_at DESC LIMIT %s",
                (h, *scope_params, int(cap)),
            )
            private = [{"kind": r[0], "note": r[1], "support_count": r[2]} for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()
    if deployment.is_production():
        # Private first, then non-hidden shared rows from other users,
        # de-duplicated, still under the same cap.
        return shared_knowledge.merge_rows(private, shared_knowledge.read_global("site_landmarks", h, cap), cap)
    return private


def render_map(host: str, *, cap: int = _RECALL_CAP) -> str:
    """A compact, prompt-ready bullet block of what aanya knows about a host,
    or '' if nothing. Pages are grouped first (the sitemap), then the richer
    how-to landmarks."""
    rows = recall(host, cap=cap)
    if not rows:
        return ""
    h = host_of(host)
    shared_rows = [r for r in rows if r.get("shared")]
    rows = [r for r in rows if not r.get("shared")]
    pages = [r for r in rows if r["kind"] == "page"]
    other = [r for r in rows if r["kind"] != "page"]
    lines: list[str] = []
    if rows:
        lines = [f"Your map of {h} (built from past visits — go straight to what you need, don't re-crawl):"]
        if pages:
            listed = ", ".join(sorted({p["note"] for p in pages}))
            lines.append(f"- pages seen: {listed}")
        for r in other:
            lines.append(f"- [{r['kind']}] {r['note']}")
    out = "\n".join(lines)
    if shared_rows:
        block = shared_knowledge.render_shared_block("site_landmarks", shared_rows)
        out = f"{out}\n\n{block}" if out else block
    return out


def known_hosts() -> list[str]:
    """Distinct hosts aanya has any map for. Used to spot a known site named
    in a request so its map can be surfaced BEFORE the first navigation."""
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT DISTINCT host FROM site_landmarks WHERE {scope_sql}",
                scope_params,
            )
            hosts = [r[0] for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()
    if deployment.is_production():
        hosts = sorted(set(hosts) | set(shared_knowledge.read_global_keys("site_landmarks")))
    return hosts


def maps_for_query(query: str, *, cap: int = _RECALL_CAP) -> str:
    """Site maps for any known host referenced in a request, so aanya knows
    the layout BEFORE she navigates. Matches a host if the host string, or its
    distinctive brand token (the label before the public suffix — 'linkedin'
    for www.linkedin.com), appears in the request. Empty when nothing matches
    or the store is down.
    """
    q = (query or "").lower()
    if not q:
        return ""
    blocks = []
    for h in known_hosts():
        # Match the full host, its registrable brand (_brand), OR a distinctive
        # leading subdomain label — users often name a site by its subdomain
        # ('taskboard' for taskboard.examplelab.ai), which _brand ('examplelab') misses.
        # Whole words only: a substring match let 'ac' (scet.ac.in) match
        # "access" and pulled unrelated maps into the prompt.
        tokens = {t for t in _host_tokens(h) if len(t) >= 4}
        if _has_word(q, h) or any(_has_word(q, t) for t in tokens):
            m = render_map(h, cap=cap)
            if m:
                blocks.append(m)
    return "\n\n".join(blocks)


# Subdomains people don't use as a name — skip these as a leading-label match.
_GENERIC_LABELS = {"www", "app", "apps", "web", "mail", "portal", "login", "account",
                   "accounts", "dashboard", "my", "home", "api", "secure", "auth", "console"}


def _host_tokens(host: str) -> set[str]:
    """Distinctive names a user might call this host by: its registrable brand
    (_brand) plus a non-generic leading subdomain label."""
    out = {_brand(host)}
    parts = [p for p in (host or "").lower().split(".") if p]
    if parts and parts[0] == "www":
        parts = parts[1:]
    if len(parts) >= 3 and parts[0] not in _GENERIC_LABELS:
        out.add(parts[0])  # the subdomain, e.g. 'taskboard'
    return {t for t in out if t}


def _brand(host: str) -> str:
    """The distinctive label of a host — the part before the public suffix.
    'www.linkedin.com' -> 'linkedin', 'jobs.uc.edu' -> 'uc'. Best-effort and
    deliberately simple (no PSL dependency): drop a leading www, then take the
    label second-from-last for a normal 2-label suffix... but really just the
    most distinctive label, which is the one before the final TLD."""
    parts = [p for p in (host or "").split(".") if p]
    if len(parts) < 2:
        return host or ""
    if parts[0] == "www":
        parts = parts[1:]
    if len(parts) < 2:
        return parts[0]
    # For a.b.com -> 'b'; for b.com -> 'b'. Take the label before the TLD,
    # skipping a second-level suffix (scet.ac.in -> 'scet', not 'ac').
    if len(parts) >= 3 and parts[-2] in _SECOND_LEVEL and len(parts[-1]) == 2:
        return parts[-3]
    return parts[-2]


_SECOND_LEVEL = {"ac", "co", "com", "edu", "gov", "net", "org", "ltd", "plc", "nic", "res", "gen"}


def _has_word(text: str, term: str) -> bool:
    return bool(term) and re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text) is not None


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


def forget(host: str, note: str | None = None) -> int:
    """Drop one landmark (by exact note, case-insensitive) or, with note=None,
    the entire map for a host. Returns rows removed."""
    h = host_of(host)
    if not h:
        return 0
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            if deployment.is_production():
                # Only the caller's own private rows — never another user's,
                # never the shared tier (admins moderate that explicitly).
                scope_sql, scope_params = user_scope.scope_clause("user_id")
                if note is None:
                    cur.execute(
                        f"DELETE FROM site_landmarks WHERE host = %s AND scope = 'user' AND {scope_sql}",
                        (h, *scope_params),
                    )
                else:
                    cur.execute(
                        "DELETE FROM site_landmarks WHERE host = %s AND lower(note) = lower(%s) "
                        f"AND scope = 'user' AND {scope_sql}",
                        (h, note.strip(), *scope_params),
                    )
            elif note is None:
                cur.execute("DELETE FROM site_landmarks WHERE host = %s", (h,))
            else:
                cur.execute(
                    "DELETE FROM site_landmarks WHERE host = %s AND lower(note) = lower(%s)",
                    (h, note.strip()),
                )
            removed = cur.rowcount
        conn.commit()
        return int(removed or 0)
    except Exception:
        return 0
    finally:
        conn.close()

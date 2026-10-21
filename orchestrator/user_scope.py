"""Shared per-user scoping primitives — the one place every self-migrating
store goes through to add a `user_id` column and apply it consistently,
instead of each store re-inventing its own scoping logic.

**Application-layer scoping only.** Every helper here just builds a WHERE
clause / stamps a value that ordinary Python code applies — there is no
Postgres row-level security (RLS) in play. RLS would enforce this at the
database layer regardless of which code path runs a query, which is real
future hardening (especially once anything queries Postgres directly outside
this codebase), but is explicitly out of scope for this pass — see
`orchestrator/auth_store.py`'s module docstring for the rest of the identity
layer this sits underneath.

**Owner semantics** (the load-bearing part): a fixed, well-known UUID
(`OWNER_USER_ID`) identifies the built-in "owner" — the identity the legacy
`AANYA_API_TOKEN` bearer resolves to (see `auth_store.owner_resolved_user()`).
Every row that existed before this feature shipped has `user_id IS NULL`
(migrating/backfilling that data is explicitly out of scope — see the
project's own instructions), so the owner's scope must include both NULL
rows AND rows freshly stamped with `OWNER_USER_ID`:

    owner scope:      user_id IS NULL OR user_id = <OWNER_USER_ID>
    other-user scope:  user_id = <uid>          (never sees NULL or others')

That is what keeps Harsh's existing data visible to his everyday app use
(constraint: production must not break) while still giving every other
account a real, exclusive scope.

**Propagation, and its known limit.** `current_user_id()` is a
`contextvars.ContextVar` — the right tool here since the server is
async/threaded and a plain module-level variable would leak across concurrent
requests. `orchestrator/server.py` sets it once per HTTP request (in ASGI
middleware, which — verified directly — is the one place a set contextvar
reliably propagates into a `def` (sync) route handler's own worker thread;
setting it inside a plain `Depends(...)` dependency does NOT propagate,
because FastAPI resolves dependencies and calls the endpoint as two separate
`anyio.to_thread.run_sync` calls, each with its own copied context). A route
that itself spawns a **new** `threading.Thread` (e.g. `/ask/stream`'s
background worker) must re-bind the token inside that thread explicitly,
mirroring the existing `activity.bind_current(session)` pattern already used
there for the same reason. Background tasks/schedules/watchers dispatched
from *within* such a thread are one hop further removed and are NOT
currently re-bound — they run as the owner regardless of which authenticated
user dispatched them. Threading identity all the way through the agentic
worker-pool is real, valuable follow-up work, deliberately left out of this
pass to keep it scoped to the identity layer plus the stores' own read/write
paths (see CLAUDE.md's entry for this feature for the full reasoning).
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
import uuid
from collections.abc import Iterator

# Fixed (not random) so it is stable across restarts/processes without a
# lookup — every user_id column can reference this row from the moment the
# schema first migrates, before any real account ever signs up.
OWNER_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")

_current_user_id: contextvars.ContextVar[uuid.UUID | None] = contextvars.ContextVar(
    "aanya_current_user_id", default=None
)


def owner_user_id() -> uuid.UUID:
    return OWNER_USER_ID


def is_owner_identity(user_id: uuid.UUID | None) -> bool:
    """True only for the built-in owner pseudo-user (the master token's
    identity). Use this where the question is "is this THE owner row / the
    owner's legacy data scope", never for permissions."""
    return user_id == OWNER_USER_ID


def is_owner(user_id: uuid.UUID | None) -> bool:
    """Owner POWERS: the master-token identity, or a signed-in account whose
    email is listed in ``AANYA_OWNER_EMAILS``.

    This governs what a caller may DO (tool policy, reading the process
    environment / owner token files, quota exemptions, watchers, legacy file
    access). It never changes whose DATA a caller sees: `scope_clause()` and
    every store keep scoping a listed account by its own user id."""
    if user_id is None:
        return False
    if user_id == OWNER_USER_ID:
        return True
    if getattr(_in_is_owner, "active", False):
        # Re-entered while resolving the email list (reading the env or the
        # database can itself ask "is this the owner?" via the credential
        # isolation view). Answer conservatively instead of recursing.
        return False
    _in_is_owner.active = True
    try:
        return _as_uuid(user_id) in _owner_email_user_ids()
    except Exception:
        return False
    finally:
        _in_is_owner.active = False


# --- AANYA_OWNER_EMAILS -----------------------------------------------------
# Resolved to user ids lazily and cached briefly, so is_owner() costs a dict
# lookup on the hot path (it is consulted on every env-var read in production
# via credentials' environ view) and at most one users-table read per TTL.
OWNER_EMAILS_ENV = "AANYA_OWNER_EMAILS"
_OWNER_IDS_TTL_S = 60.0
_owner_ids_cache: tuple[float, str, frozenset] | None = None
_owner_ids_lock = threading.RLock()  # re-entrant: the lookup may read env vars, which can call is_owner()
_owner_ids_resolving = False


_in_is_owner = threading.local()


def owner_emails() -> frozenset[str]:
    import os

    # The real process environment, even when credentials' per-user view has
    # replaced os.environ (that view itself consults is_owner()).
    env = getattr(os.environ, "_base", None) or os.environ
    raw = env.get(OWNER_EMAILS_ENV) or ""
    return frozenset(p.strip().lower() for p in raw.split(",") if p.strip())


def _as_uuid(value) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _owner_email_user_ids() -> frozenset:
    """User ids whose account email is listed in AANYA_OWNER_EMAILS. Empty
    when the setting is unset (no DB access at all). On a store outage the
    last good answer is kept (or empty — fail closed)."""
    global _owner_ids_cache, _owner_ids_resolving
    emails = owner_emails()
    if not emails:
        return frozenset()
    import time

    key = ",".join(sorted(emails))
    now = time.monotonic()
    cached = _owner_ids_cache
    if cached is not None and cached[1] == key and now - cached[0] < _OWNER_IDS_TTL_S:
        return cached[2]
    with _owner_ids_lock:
        cached = _owner_ids_cache
        if cached is not None and cached[1] == key and now - cached[0] < _OWNER_IDS_TTL_S:
            return cached[2]
        if _owner_ids_resolving:  # re-entered from inside the lookup itself
            return cached[2] if cached is not None and cached[1] == key else frozenset()
        _owner_ids_resolving = True
        try:
            ids = _lookup_owner_ids(emails)
        finally:
            _owner_ids_resolving = False
        if ids is None:
            # Store unreachable: keep the last good set for this key, and
            # retry soon rather than caching the failure for a whole TTL.
            prev = cached[2] if cached is not None and cached[1] == key else frozenset()
            _owner_ids_cache = (now - _OWNER_IDS_TTL_S + 5.0, key, prev)
            return prev
        _owner_ids_cache = (now, key, ids)
        return ids


def _lookup_owner_ids(emails: frozenset[str]) -> frozenset | None:
    try:
        from . import auth_store

        return auth_store.user_ids_for_emails(emails)
    except Exception:
        return None


def clear_owner_cache() -> None:
    """Forget resolved owner-email ids (tests; after an account is created)."""
    global _owner_ids_cache
    with _owner_ids_lock:
        _owner_ids_cache = None


def set_current_user_id(user_id: uuid.UUID | None):
    """Bind the resolved caller for this context. Returns a token for reset()."""
    return _current_user_id.set(user_id)


def reset_current_user_id(token) -> None:
    try:
        _current_user_id.reset(token)
    except Exception:
        pass


@contextlib.contextmanager
def acting_as(user_id: uuid.UUID | None) -> Iterator[None]:
    """Temporarily bind ``user_id`` as the effective caller for scoped
    store reads/writes, then restore whatever was bound before.

    Used by admin endpoints that need to inspect another user's
    conversations/memories (and by tests) without permanently changing the
    request-scoped identity. Always restores in a ``finally`` block so an
    exception mid-body cannot leave the wrong user stamped on the context.
    """
    token = set_current_user_id(user_id)
    try:
        yield
    finally:
        reset_current_user_id(token)


def current_user_id() -> uuid.UUID | None:
    return _current_user_id.get()


def effective_user_id() -> uuid.UUID:
    """The user id to scope reads/writes by. Defaults to the owner when
    nothing is bound — e.g. a one-shot CLI run, a background worker thread
    that never re-bound the context, or any store call made outside a
    request at all. This is what keeps every existing non-HTTP entry point
    (aanya, aanya-voice, aanya-chat, aanya-scheduler, aanya-watchers, ...)
    behaving exactly as it did before this feature existed."""
    return current_user_id() or OWNER_USER_ID


def stamp_user_id() -> uuid.UUID:
    """The value to write into a new row's `user_id` column."""
    return effective_user_id()


def add_user_id_column(cur, table: str) -> None:
    """Idempotent DDL: add the scoping column + a plain index to `table`.
    `table` is always a fixed, code-controlled string (never user input), so
    an f-string here is the same safe pattern this project already uses for
    static table/column names elsewhere.
    """
    cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS user_id UUID")
    cur.execute(f"CREATE INDEX IF NOT EXISTS {table}_user_id_idx ON {table} (user_id)")


def scope_clause(column: str = "user_id") -> tuple[str, tuple]:
    """A SQL boolean expression (plus its params, for a plain %s-placeholder
    query) that restricts a query to the effective user's rows — including
    pre-existing NULL rows when the effective user is the owner (see the
    module docstring). Combine with other WHERE clauses via AND.

    Usage:
        clause, params = scope_clause()
        cur.execute(f"SELECT ... FROM t WHERE {clause}", params)
    """
    uid = effective_user_id()
    if uid == OWNER_USER_ID:
        return f"({column} IS NULL OR {column} = %s)", (uid,)
    return f"{column} = %s", (uid,)


# ---------------------------------------------------------------------------
# Identity across a process boundary.
#
# A detached background learner (workflow capture, reflection) is started with
# `subprocess.Popen` and has an empty context: it would run as the OWNER, read
# the owner's exchange table, and — for a non-owner's exchange id — find
# nothing (or, worse, act on the wrong user's data). The parent therefore
# passes whose run this is in the environment, and the child binds it first.
# ---------------------------------------------------------------------------
RUN_AS_ENV = "AANYA_RUN_AS_USER"


def subprocess_env(base: dict | None = None) -> dict | None:
    """The environment to give a detached child so it acts as the CURRENT user.
    None (inherit as-is) when no non-default identity is bound, so dev/owner
    spawns are byte-identical to before."""
    uid = current_user_id()
    if uid is None or uid == OWNER_USER_ID:
        return None
    import os

    env = dict(base if base is not None else os.environ)
    env[RUN_AS_ENV] = str(uid)
    return env


def bind_from_env() -> None:
    """Child side of `subprocess_env`: bind the identity the parent passed (a
    no-op when absent or malformed — the child then runs as the owner, as it
    always did)."""
    import os

    raw = (os.environ.get(RUN_AS_ENV) or "").strip()
    if not raw:
        return
    try:
        set_current_user_id(uuid.UUID(raw))
    except ValueError:
        pass

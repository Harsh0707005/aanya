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

That is what keeps Harsh's existing data visible to his everyday PWA use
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


def is_owner(user_id: uuid.UUID | None) -> bool:
    return user_id == OWNER_USER_ID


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

"""Per-user credentials and environment isolation for a shared (production)
aanya server.

THE PROBLEM
-----------
Every integration tool (Google, Trello, AWS, GitHub, Notion, Outlook, Render,
GoDaddy, Zerodha, ...) reads its credentials from the SERVER PROCESS
ENVIRONMENT (``os.environ``: GOOGLE_CLIENT_ID, AWS_<ACCOUNT>_ACCESS_KEY_ID, ...)
and caches OAuth tokens as FILES under ``~/.aanya/``. That is exactly right for
one person on their own machine and exactly wrong on a shared server: a second
user's aanya would act with the OWNER's accounts.

THE MODEL
---------
Three pieces, all inert unless ``AANYA_DEPLOYMENT=production`` (see
``deployment.py``; ``dev`` is byte-for-byte today's behaviour):

1. A VAULT (``user_credentials`` table). Each user's own integration secrets,
   encrypted with Fernet under ``AANYA_VAULT_KEY`` (comma-separated keys allowed,
   newest first, for rotation). Each ciphertext also binds its (user, name), so a
   database-level swap of two rows fails to decrypt instead of handing user B's
   secret to user A.

2. ENVIRONMENT ISOLATION (``install_isolation``). ``os.environ`` is replaced by a
   view whose answer depends on the effective user (``user_scope``):
     * the OWNER (and any context with no user bound: startup, daemons, CLIs)
       sees the real environment, exactly as today;
     * any OTHER user sees every non-credential variable and every PLATFORM
       credential (LLM provider keys, DATABASE_URL, AANYA_*, SerpAPI, ...), but
       for an INTEGRATION credential sees only THEIR OWN vault value — never the
       owner's. Absent a vault value the answer is "not set", so the tool says
       "not configured".
   The same view is what subprocesses inherit: ``subprocess.Popen`` is wrapped so
   a child started for a non-owner gets that view (not the raw C environment,
   which would carry the owner's secrets), minus the server's own master
   secrets (AANYA_API_TOKEN, AANYA_BRIDGE_SECRET, AANYA_VAULT_KEY).
   ``ThreadPoolExecutor.submit`` is wrapped to run in the submitter's context,
   so the identity follows work into pool threads as it already does through
   ``core._run_parallel`` and ``tasks.runner``.

3. PER-USER FILES (``user_data_dir`` / ``UserDataDir``). OAuth token caches,
   deploy keys and the like live under ``~/.aanya/<name>`` for the owner (path
   unchanged, so existing tokens keep working) and ``~/.aanya/users/<uuid>/<name>``
   (mode 0700) for anyone else in production.

CLASSIFYING A NAME (``classify``)
---------------------------------
  platform     explicit allow-list / prefixes (ANTHROPIC_/OPENAI_/DEEPSEEK_/
               GEMINI_ keys, DATABASE_URL, SERP_API_KEY, AANYA_*, VOICE_*, ...):
               NEVER masked; the server needs them for every user.
  integration  matches a connector catalog field or pattern, an integration
               prefix (GOOGLE_, TRELLO_, GITHUB_, NOTION_, OUTLOOK_, AWS_, ...),
               or is "credential-shaped" (contains SECRET/TOKEN/PASSWORD/API_KEY/
               ACCESS_KEY/CLIENT_ID/...) and not platform: masked for non-owners.
               Fail closed — an unknown secret-looking name is masked.
  plain        everything else (PATH, HOME, LANG, ...): passes through.

THREAT MODEL
------------
Guarantees (production, non-owner caller): the owner's integration secrets and
OAuth token files cannot be read or used through ``os.environ``/``os.getenv``,
through child-process environments, through the per-user token/key directories
(they are separate), or through the connectors API (status probes run in the
caller's isolated environment; credentials a non-owner submits go to their vault,
never to the server ``.env`` or the shared process environment; responses are
scrubbed of every secret in the caller's view AND of the server's own).

Does NOT guarantee: a tool that runs arbitrary code on the SERVER can read the
server's files and memory (``.env``, ``/proc/<pid>/environ``, ``~/.aanya/*``)
no matter what ``os.environ`` says. Keeping shell/filesystem/agent tools away
from non-owners on the server is the TOOL POLICY's job (tools/policy.py: such
tools are owner-only or run on the user's own device). Also not covered:
``os.environb`` and ``os.system``/``os.exec*`` (they read the C environment
directly; nothing in the codebase uses them), long-lived threads started from a
request without re-binding the user (they run as the owner — the existing
``user_scope`` default), and the schedule/watcher dispatchers (they run as the
owner today; a non-owner's schedules need identity re-binding there).

Values never appear in logs, reprs or exceptions from this module.
"""

from __future__ import annotations

import collections.abc
import concurrent.futures
import contextvars
import inspect
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Iterator

from . import db, deployment, user_scope

try:  # pragma: no cover - psycopg is a hard dependency; guard for tooling
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

# ---------------------------------------------------------------------------
# Name classification
# ---------------------------------------------------------------------------

PLATFORM = "platform"
INTEGRATION = "integration"
PLAIN = "plain"

# Exact names the PLATFORM owns and every user's requests may need.
_PLATFORM_EXACT = frozenset(
    """
    DATABASE_URL MODEL_PROVIDER
    ANTHROPIC_API_KEY ANTHROPIC_MODEL ANTHROPIC_MAX_TOKENS
    OPENAI_API_KEY OPENAI_MODEL OPENAI_TRANSCRIBE_MODEL
    DEEPSEEK_API_KEY DEEPSEEK_BASE_URL DEEPSEEK_MODEL DEEPSEEK_STOP
    GEMINI_API_KEY GEMINI_BASE_URL GEMINI_MODEL GEMINI_STOP
    SERP_API_KEY SERPAPI_API_KEY PICOVOICE_ACCESS_KEY GROK_API_KEY XAI_API_KEY
    GITHUB_WEBHOOK_SECRET RESEND_API_KEY RESEND_DOITAANYA_API_KEY CURSOR_API_KEY
    AWS_REGION AWS_DEFAULT_REGION
    VISION_PROVIDER VISION_MODEL
    """.split()
)
# Families the platform owns outright.
_PLATFORM_PREFIXES = (
    "AANYA_", "VOICE_", "VISION_", "OPENAI_", "ANTHROPIC_", "DEEPSEEK_",
    "GEMINI_", "PICOVOICE_", "RESEND_",
    # the operator's Composio project; per-user isolation is the Composio user id
    "COMPOSIO_",
)
# Platform secrets the server needs in-process but a non-owner's child process
# (or anything reading the environment on their behalf) must not inherit.
_CHILD_STRIP = frozenset({"AANYA_API_TOKEN", "AANYA_BRIDGE_SECRET", "AANYA_VAULT_KEY"})
# Platform-prefixed names that are nonetheless never visible to non-owners.
_NEVER_VISIBLE = frozenset({"AANYA_VAULT_KEY"})

# Per-service families that hold an individual's integration credentials.
_INTEGRATION_PREFIXES = (
    "GOOGLE_", "TRELLO_", "GITHUB_", "NOTION_", "OUTLOOK_", "RENDER_", "GODADDY_",
    "ZERODHA_", "AWS_", "WHATSAPP_", "META_", "INSTAGRAM_", "IMAGE_HARVEST_",
    "HIBP_", "INTELX_", "LINKEDIN_", "SLACK_", "TWILIO_", "STRIPE_", "ZOOM_",
    "DISCORD_", "TELEGRAM_", "TWITTER_", "MICROSOFT_", "AZURE_", "GCP_",
    "CLOUDFLARE_", "DIGITALOCEAN_", "VERCEL_",
)
# Words that make an otherwise-unknown name look like a secret (fail closed).
_SECRET_MARKERS = (
    "SECRET", "TOKEN", "PASSWORD", "PASSWD", "API_KEY", "APIKEY", "ACCESS_KEY",
    "PRIVATE_KEY", "CREDENTIAL", "CLIENT_ID", "TENANT_ID", "KEY_ID", "SESSION_KEY",
)

# The PLATFORM'S OAuth apps — the operator registers ONE Google app and ONE
# Microsoft app for the whole server, so a user connecting Gmail or Outlook only
# authorizes THEIR account and never creates a cloud project or pastes a client
# secret. These are the app's identity, not anyone's tokens (tokens live in each
# user's private token directory), so they are PLATFORM names: never masked from
# non-owners, never user-settable, and never in a user's vault. Everything
# else in these families (GOOGLE_*, OUTLOOK_<ACCOUNT>_* ...) stays a per-user /
# owner integration credential. Keyed by connector id for the Connectors layer.
PLATFORM_OAUTH_APPS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # connector id: (required names, optional names)
    "google": (("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"), ("GOOGLE_REDIRECT_URI",)),
    # Microsoft: a multi-tenant app; a public client needs no secret.
    "outlook": (("OUTLOOK_PLATFORM_CLIENT_ID",), ("OUTLOOK_PLATFORM_CLIENT_SECRET", "OUTLOOK_PLATFORM_REDIRECT_URI")),
}
_PLATFORM_OAUTH_NAMES = frozenset(
    n for required, optional in PLATFORM_OAUTH_APPS.values() for n in (*required, *optional)
)


def platform_oauth_configured(connector_id: str) -> bool:
    """Whether the operator has set this connector's platform OAuth app (every
    required name has a value). Reads the real process environment: these
    names are platform names, visible to every user's requests."""
    spec = PLATFORM_OAUTH_APPS.get(connector_id)
    if spec is None:
        return False
    return all((os.environ.get(n) or "").strip() for n in spec[0])


_catalog_names: frozenset[str] | None = None
_catalog_patterns: list[re.Pattern] | None = None


def _load_catalog() -> None:
    """Derive the connector catalog's env names and patterns once. Failure to
    read the catalog only narrows the explicit list; the prefix and marker rules
    still apply, so isolation never gets weaker."""
    global _catalog_names, _catalog_patterns
    if _catalog_names is not None:
        return
    names: list[str] = []
    pats: list[re.Pattern] = []
    try:
        from . import connectors

        for spec in connectors._all_specs():
            for field in spec.fields:
                names.append(field.env.upper())
            if spec.env_pattern:
                pats.append(re.compile(spec.env_pattern, re.I))
    except Exception:
        pass
    _catalog_names, _catalog_patterns = frozenset(names), pats


def classify(name: str) -> str:
    """'platform' | 'integration' | 'plain' for an environment variable name."""
    upper = (name or "").strip().upper()
    if not upper:
        return PLAIN
    if upper in _NEVER_VISIBLE:
        return INTEGRATION  # hidden from non-owners like an integration secret
    if upper in _PLATFORM_OAUTH_NAMES:
        return PLATFORM  # the operator's shared OAuth app, see PLATFORM_OAUTH_APPS
    if upper in _PLATFORM_EXACT or upper.startswith(_PLATFORM_PREFIXES):
        return PLATFORM
    _load_catalog()
    if upper in (_catalog_names or ()):
        return INTEGRATION
    if any(p.match(upper) for p in (_catalog_patterns or ())):
        return INTEGRATION
    if upper.startswith(_INTEGRATION_PREFIXES):
        return INTEGRATION
    if any(marker in upper for marker in _SECRET_MARKERS):
        return INTEGRATION
    return PLAIN


def is_integration_credential(name: str) -> bool:
    return classify(name) == INTEGRATION


def is_platform(name: str) -> bool:
    return classify(name) == PLATFORM


# ---------------------------------------------------------------------------
# The vault
# ---------------------------------------------------------------------------


class VaultError(Exception):
    """A vault operation failed. The message never contains a credential value."""


_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")
_SEP = "\x1f"
_CACHE_TTL_S = 30.0
_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_credentials (
    user_id UUID NOT NULL,
    name TEXT NOT NULL,
    value_enc BYTEA NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, name)
);
"""
# Same shared advisory-lock key every self-migrating module uses (see memory/store.py).
_SCHEMA_LOCK_KEY = 727001
_schema_ready = False
_schema_lock = threading.Lock()
_loading = threading.local()
_cache: dict[uuid.UUID, tuple[float, dict[str, str]]] = {}
_cache_lock = threading.Lock()
_warned_no_key = False


def _base_environ():
    """The REAL process environment, even after isolation replaced os.environ."""
    env = os.environ
    return env._base if isinstance(env, IsolatedEnviron) else env


def _fernet():
    raw = (_base_environ().get("AANYA_VAULT_KEY") or "").strip()
    if not raw:
        return None
    try:
        from cryptography.fernet import Fernet, MultiFernet

        keys = [Fernet(k.strip().encode()) for k in raw.split(",") if k.strip()]
    except Exception as exc:
        raise VaultError("AANYA_VAULT_KEY is not a valid Fernet key (python -m orchestrator.credentials generate-key)") from exc
    return MultiFernet(keys) if len(keys) > 1 else keys[0]


def vault_enabled() -> bool:
    try:
        return _fernet() is not None
    except VaultError:
        return False


def generate_key() -> str:
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode()


def _connect():
    dsn = _base_environ().get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
    except Exception as exc:
        print(f"[credentials] warning: vault store unavailable: {type(exc).__name__}", file=sys.stderr)
        return None
    global _schema_ready
    if not _schema_ready:
        with _schema_lock:
            if not _schema_ready:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                        cur.execute(_SCHEMA)
                    conn.commit()
                    _schema_ready = True
                except Exception as exc:
                    print(f"[credentials] warning: vault schema init failed: {type(exc).__name__}", file=sys.stderr)
                    try:
                        conn.rollback()
                    except Exception:
                        pass
    return conn


def _uid(user_id) -> uuid.UUID:
    if user_id is None:
        return user_scope.effective_user_id()
    return user_id if isinstance(user_id, uuid.UUID) else uuid.UUID(str(user_id))


def _norm_name(name: str) -> str:
    upper = (name or "").strip().upper()
    if not _NAME_RE.match(upper):
        raise VaultError("credential names must look like ENV_VAR_NAMES")
    return upper


def _seal(f, uid: uuid.UUID, name: str, value: str) -> bytes:
    return f.encrypt(f"{uid}{_SEP}{name}{_SEP}{value}".encode("utf-8"))


def _open(f, uid: uuid.UUID, name: str, blob: bytes) -> str | None:
    try:
        plain = f.decrypt(bytes(blob)).decode("utf-8")
    except Exception:
        return None
    head = f"{uid}{_SEP}{name}{_SEP}"
    # A ciphertext moved to another (user, name) decrypts but fails this check.
    return plain[len(head):] if plain.startswith(head) else None


def _invalidate(uid: uuid.UUID | None = None) -> None:
    with _cache_lock:
        if uid is None:
            _cache.clear()
        else:
            _cache.pop(uid, None)


def set(name: str, value: str, user_id=None) -> None:  # noqa: A001 - public API name
    """Store one integration credential for a user (encrypted)."""
    uid = _uid(user_id)
    key = _norm_name(name)
    if classify(key) != INTEGRATION:
        raise VaultError(f"{key} is managed by the platform and cannot be set per user")
    if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
        raise VaultError("a credential value must be a non-empty single line")
    f = _fernet()
    if f is None:
        raise VaultError("the credential vault is not configured (set AANYA_VAULT_KEY)")
    conn = _connect()
    if conn is None:
        raise VaultError("the credential store is unavailable")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO user_credentials (user_id, name, value_enc, updated_at) "
                "VALUES (%s, %s, %s, now()) "
                "ON CONFLICT (user_id, name) DO UPDATE SET value_enc = EXCLUDED.value_enc, updated_at = now()",
                (uid, key, _seal(f, uid, key, value)),
            )
        conn.commit()
    except VaultError:
        raise
    except Exception as exc:
        raise VaultError(f"could not save credential ({type(exc).__name__})") from None
    finally:
        conn.close()
    _invalidate(uid)


def _load_user(uid: uuid.UUID) -> dict[str, str]:
    """All of a user's decrypted credentials, cached briefly. Never raises:
    any failure is an empty mapping (fail closed)."""
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(uid)
        if hit and now - hit[0] < _CACHE_TTL_S:
            return hit[1]
    if getattr(_loading, "active", False):
        return {}
    _loading.active = True
    try:
        f = _fernet()
        if f is None:
            return {}
        conn = _connect()
        if conn is None:
            return {}
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT name, value_enc FROM user_credentials WHERE user_id = %s", (uid,))
                rows = cur.fetchall()
        finally:
            conn.close()
        out: dict[str, str] = {}
        for name, blob in rows:
            value = _open(f, uid, name, blob)
            if value is not None:
                out[name] = value
        with _cache_lock:
            _cache[uid] = (now, out)
        return out
    except Exception:
        return {}
    finally:
        _loading.active = False


def get(name: str, user_id=None) -> str | None:
    uid = _uid(user_id)
    try:
        key = _norm_name(name)
    except VaultError:
        return None
    return _load_user(uid).get(key)


def names(user_id=None) -> list[str]:
    """The names (never the values) a user has stored."""
    return sorted(_load_user(_uid(user_id)))


def delete(name: str, user_id=None) -> bool:
    uid = _uid(user_id)
    key = _norm_name(name)
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM user_credentials WHERE user_id = %s AND name = %s", (uid, key))
            removed = cur.rowcount > 0
        conn.commit()
    except Exception:
        return False
    finally:
        conn.close()
    _invalidate(uid)
    return removed


def delete_matching(predicate, user_id=None) -> list[str]:
    """Delete every stored name for which ``predicate(name)`` is true; returns
    the names removed."""
    uid = _uid(user_id)
    gone = []
    for name in list(_load_user_fresh(uid)):
        if predicate(name) and delete(name, uid):
            gone.append(name)
    return gone


def _load_user_fresh(uid: uuid.UUID) -> dict[str, str]:
    _invalidate(uid)
    return _load_user(uid)


def rotate_key(old: str, new: str) -> int:
    """Re-encrypt every row from the ``old`` key (or key list) to ``new``.
    Returns the number of rows rewritten. Rows that do not decrypt under
    ``old`` are left untouched (and not counted)."""
    from cryptography.fernet import Fernet, MultiFernet

    old_f = MultiFernet([Fernet(k.strip().encode()) for k in old.split(",") if k.strip()])
    new_f = Fernet(new.strip().split(",")[0].strip().encode())
    conn = _connect()
    if conn is None:
        raise VaultError("the credential store is unavailable")
    rewritten = 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, name, value_enc FROM user_credentials")
            rows = cur.fetchall()
            for uid, name, blob in rows:
                value = _open(old_f, uid, name, blob)
                if value is None:
                    continue
                cur.execute(
                    "UPDATE user_credentials SET value_enc = %s, updated_at = now() WHERE user_id = %s AND name = %s",
                    (_seal(new_f, uid, name, value), uid, name),
                )
                rewritten += 1
        conn.commit()
    finally:
        conn.close()
    _invalidate()
    return rewritten


# ---------------------------------------------------------------------------
# Environment isolation
# ---------------------------------------------------------------------------

_installed: dict = {}


class IsolatedEnviron(collections.abc.MutableMapping):
    """Drop-in for ``os.environ`` whose answers depend on the effective user."""

    def __init__(self, base):
        self._base = base
        self._overlay: dict[uuid.UUID, dict[str, str | None]] = {}

    # -- who is asking ------------------------------------------------------
    @staticmethod
    def _uid() -> uuid.UUID:
        return user_scope.effective_user_id()

    def _owner(self) -> bool:
        return user_scope.is_owner(self._uid())

    def _vault_for(self, uid: uuid.UUID) -> dict[str, str]:
        merged = dict(_load_user(uid))
        for k, v in self._overlay.get(uid, {}).items():
            if v is None:
                merged.pop(k, None)
            else:
                merged[k] = v
        return merged

    # -- reads --------------------------------------------------------------
    def __getitem__(self, key):
        if getattr(_loading, "active", False) or self._owner():
            return self._base[key]
        kind = classify(key)
        if kind != INTEGRATION:
            return self._base[key]
        mine = self._vault_for(self._uid())
        upper = key.upper()
        if upper in mine:
            return mine[upper]
        raise KeyError(key)

    def __contains__(self, key):
        try:
            self[key]
            return True
        except KeyError:
            return False

    def __iter__(self) -> Iterator[str]:
        if getattr(_loading, "active", False) or self._owner():
            return iter(list(self._base))
        names_ = [k for k in list(self._base) if classify(k) != INTEGRATION]
        names_.extend(k for k in self._vault_for(self._uid()) if k not in names_)
        return iter(names_)

    def __len__(self) -> int:
        return len(list(iter(self)))

    # -- writes -------------------------------------------------------------
    def __setitem__(self, key, value):
        if self._owner() or classify(key) != INTEGRATION:
            self._base[key] = value
            return
        # A non-owner never writes a shared secret into the process environment;
        # it lives only in their private in-memory overlay for this process.
        self._overlay.setdefault(self._uid(), {})[str(key).upper()] = str(value)

    def __delitem__(self, key):
        if self._owner() or classify(key) != INTEGRATION:
            del self._base[key]
            return
        self._overlay.setdefault(self._uid(), {})[str(key).upper()] = None

    # -- conveniences os.environ has ---------------------------------------
    def copy(self) -> dict[str, str]:
        return dict(self.items())

    def __repr__(self) -> str:
        shown = {k: ("<hidden>" if classify(k) == INTEGRATION else "<set>") for k in self}
        return f"environ({shown!r})"

    def __ior__(self, other):
        self.update(other)
        return self

    def __or__(self, other):
        new = dict(self)
        new.update(other)
        return new

    def __ror__(self, other):
        new = dict(other)
        new.update(self)
        return new

    def __getattr__(self, name):
        # Anything else (putenv hooks, encodekey, ...) belongs to the real
        # environ; the raw backing store (data/_data) is deliberately NOT exposed.
        if name in ("data", "_data"):
            raise AttributeError(name)
        return getattr(self._base, name)


def environ_for(user_id=None) -> dict[str, str]:
    """The environment ``user_id`` would see, as a plain dict (for explicit
    use, e.g. building a child-process env)."""
    uid = _uid(user_id)
    base = dict(_base_environ())
    if user_scope.is_owner(uid):
        return base
    view = {k: v for k, v in base.items() if classify(k) != INTEGRATION}
    view.update(_load_user(uid))
    return view


def _child_env_for_current() -> dict[str, str] | None:
    """The env a subprocess started right now should inherit, or None to leave
    the normal (unchanged) inheritance alone — which is always the case for the
    owner."""
    uid = user_scope.effective_user_id()
    if user_scope.is_owner(uid):
        return None
    env = environ_for(uid)
    for k in _CHILD_STRIP:
        env.pop(k, None)
    return env


def install_isolation() -> bool:
    """Install per-user environment isolation. Production only; idempotent.
    Call once at server startup, AFTER dotenv has loaded. Returns whether it is
    active."""
    global _warned_no_key
    if not deployment.is_production():
        return False
    if _installed:
        return True
    if not vault_enabled() and not _warned_no_key:
        _warned_no_key = True
        print(
            "[credentials] WARNING: AANYA_DEPLOYMENT=production but AANYA_VAULT_KEY is not set. "
            "Non-owner users cannot store integration credentials, so integrations will report "
            "'not configured' for them (the owner is unaffected). Generate a key with: "
            "python -m orchestrator.credentials generate-key",
            file=sys.stderr, flush=True,
        )
    real = os.environ
    wrapper = IsolatedEnviron(real)
    os.environ = wrapper  # os.getenv resolves ``environ`` through the os module globals

    orig_init = subprocess.Popen.__init__
    params = list(inspect.signature(orig_init).parameters)
    env_pos = params.index("env") - 1  # position among args AFTER self

    def _popen_init(self, *args, **kwargs):
        args = list(args)
        given = kwargs.get("env") if "env" in kwargs else (args[env_pos] if len(args) > env_pos else None)
        if given is None:
            child = _child_env_for_current()
            if child is not None:
                if "env" in kwargs or len(args) <= env_pos:
                    kwargs["env"] = child
                else:
                    args[env_pos] = child
        return orig_init(self, *args, **kwargs)

    _popen_init.__wrapped__ = orig_init  # type: ignore[attr-defined]
    subprocess.Popen.__init__ = _popen_init  # type: ignore[method-assign]

    orig_submit = concurrent.futures.ThreadPoolExecutor.submit

    def _submit(self, fn, /, *a, **kw):
        ctx = contextvars.copy_context()
        return orig_submit(self, ctx.run, fn, *a, **kw)

    _submit.__wrapped__ = orig_submit  # type: ignore[attr-defined]
    concurrent.futures.ThreadPoolExecutor.submit = _submit  # type: ignore[method-assign]

    _installed.update(real=real, popen=orig_init, submit=orig_submit)
    return True


def uninstall_isolation() -> None:
    """Restore the stock environment and patched stdlib hooks (tests)."""
    if not _installed:
        return
    os.environ = _installed["real"]
    subprocess.Popen.__init__ = _installed["popen"]  # type: ignore[method-assign]
    concurrent.futures.ThreadPoolExecutor.submit = _installed["submit"]  # type: ignore[method-assign]
    _installed.clear()


def isolation_active() -> bool:
    return bool(_installed)


def all_secret_values() -> list[str]:
    """Every secret-looking value in the REAL environment (longest first) — used
    to scrub responses to non-owners even of values they cannot see."""
    out = []
    for key, value in dict(_base_environ()).items():
        if value and len(value) >= 12 and (
            classify(key) == INTEGRATION or any(m in key.upper() for m in _SECRET_MARKERS)
        ):
            out.append(value)
    out.sort(key=len, reverse=True)
    return out


# ---------------------------------------------------------------------------
# Per-user files
# ---------------------------------------------------------------------------


def _aanya_root() -> Path:
    return Path.home() / ".aanya"


def _per_user_files_active() -> bool:
    return deployment.is_production() and not user_scope.is_owner(user_scope.effective_user_id())


def user_root(user_id=None) -> Path:
    """``~/.aanya`` for the owner / dev, else ``~/.aanya/users/<uuid>`` (0700)."""
    uid = _uid(user_id)
    if not deployment.is_production() or user_scope.is_owner(uid):
        return _aanya_root()
    path = _aanya_root() / "users" / str(uid)
    try:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    return path


def user_data_dir(name: str, user_id=None) -> Path:
    """The directory for ``name`` (a token cache, key store, ...) belonging to
    ``user_id`` (default: the effective user). ``name=""`` is the user's root."""
    root = user_root(user_id)
    return root / name if name else root


def delete_user_data(name: str, user_id=None) -> bool:
    """Remove a user's ``name`` directory (never the owner's in dev)."""
    if not name:
        return False
    path = user_data_dir(name, user_id)
    try:
        shutil.rmtree(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


class UserDataDir(os.PathLike):
    """A path that resolves to the CURRENT user's directory every time it is
    used — so a module-level ``_TOKEN_DIR = UserDataDir("google_tokens")`` keeps
    working unchanged for the owner and dev while giving each production user
    their own. Behaves like a ``pathlib.Path`` for ``/``, ``glob``, ``mkdir``,
    ``is_dir``, ``name``, ``str`` and ``open``."""

    def __init__(self, name: str):
        self._name = name

    def _resolve(self) -> Path:
        return user_data_dir(self._name)

    def __fspath__(self) -> str:
        return os.fspath(self._resolve())

    def __truediv__(self, other):
        return self._resolve() / other

    def __rtruediv__(self, other):
        return other / self._resolve()

    def __str__(self) -> str:
        return str(self._resolve())

    def __repr__(self) -> str:
        return f"UserDataDir({self._name!r})"

    def __eq__(self, other) -> bool:
        if isinstance(other, UserDataDir):
            return self._resolve() == other._resolve()
        try:
            return self._resolve() == Path(other)
        except TypeError:
            return NotImplemented

    def __hash__(self) -> int:
        return hash(self._resolve())

    def __getattr__(self, attr):
        if attr.startswith("__"):
            raise AttributeError(attr)
        return getattr(self._resolve(), attr)


class UserScopedCache(collections.abc.MutableMapping):
    """A dict whose entries are private to the user who stored them.

    The OAuth tools keep an in-process ``_token_cache`` keyed only by account
    NAME. On a shared server two users who both call an account "default" would
    be served each other's cached access token. In production, for a non-owner,
    keys here become ``(user_id, key)``; the owner and dev keep the plain key, so
    nothing changes for them. Iteration, ``in``, ``len`` and ``keys()`` show only
    the CALLER's entries (the owner sees plain keys); ``clear()`` drops everyone's.
    """

    def __init__(self):
        self._d: dict = {}
        self._lock = threading.RLock()

    @staticmethod
    def _scope():
        if _per_user_files_active():
            return user_scope.effective_user_id()
        return None

    def _k(self, key):
        scope = self._scope()
        return key if scope is None else (scope, key)

    def __getitem__(self, key):
        with self._lock:
            return self._d[self._k(key)]

    def __setitem__(self, key, value):
        with self._lock:
            self._d[self._k(key)] = value

    def __delitem__(self, key):
        with self._lock:
            del self._d[self._k(key)]

    def __iter__(self):
        scope = self._scope()
        with self._lock:
            keys = list(self._d)
        if scope is None:
            return iter([k for k in keys if not isinstance(k, tuple)])
        return iter([k[1] for k in keys if isinstance(k, tuple) and k[0] == scope])

    def __len__(self):
        return len(list(iter(self)))

    def clear(self):
        with self._lock:
            self._d.clear()

    def __repr__(self):
        return f"UserScopedCache({len(self)} entries)"


# ---------------------------------------------------------------------------
# CLI:  python -m orchestrator.credentials generate-key | list --user UUID
#                                           | rotate --old K --new K
# ---------------------------------------------------------------------------


def _main(argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m orchestrator.credentials")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("generate-key", help="print a new vault key")
    p_list = sub.add_parser("list", help="list credential NAMES stored for a user")
    p_list.add_argument("--user", required=True)
    p_rot = sub.add_parser("rotate", help="re-encrypt every credential under a new key")
    p_rot.add_argument("--old", required=True)
    p_rot.add_argument("--new", required=True)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "generate-key":
            print(generate_key())
        elif args.cmd == "list":
            for n in names(args.user):
                print(n)
        elif args.cmd == "rotate":
            print(f"re-encrypted {rotate_key(args.old, args.new)} credential(s)")
    except VaultError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main(sys.argv[1:]))

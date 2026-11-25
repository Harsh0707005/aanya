"""Desktop release notices — email active users when a new app version ships.

Watches the same published release feed the desktop updater reads and, when a
version appears that has never been handled, sends each active account one
"aanya <version> is out" email through ``notify``.

**Idempotency is the whole point.** The durable state is one Postgres row per
version (``release_notices``). Sending is *claim first, then send*: the row is
created with ``INSERT ... ON CONFLICT DO NOTHING RETURNING`` and only the
process that actually created it owns the send. So a restart, a redeploy, two
servers running the watcher at once, or a re-run of the CLI can never produce a
second copy of a version's mail. The trade-off is deliberate: if the process
dies mid-send, the rest of that version's mail is NOT retried (at-most-once) —
a duplicate to users is worse than a missing notice the operator can resend.

**First run seeds, it does not send.** With an empty state table the current
feed version is recorded as a ``seed`` baseline and nobody is mailed, so
deploying this never retroactively announces a version that was already out.
``--notify-version V --include-seeded`` is the one-time, operator-triggered
go-live path for announcing a version whose only row is a seed.

**Fail closed.** No ``DATABASE_URL`` / unreachable database means no durable
claim is possible, so nothing is sent. Same for a feed that is unreachable or
fails validation: an unvalidated version is never emailed.

Conventions mirror ``notify.py`` (soft-fail, ``[release-notice]`` stderr log
lines, injectable test seams), ``autodeploy.py`` (idempotent daemon-thread
watcher) and ``schedules/store.py`` (self-migrating, best-effort Postgres).

CLI::

    python -m orchestrator.release_notices                 # --check (default)
    python -m orchestrator.release_notices --dry-run
    python -m orchestrator.release_notices --status
    python -m orchestrator.release_notices --seed-version 1.2.3
    python -m orchestrator.release_notices --notify-version 1.2.3 \\
        [--extra-to me@example.org ...] [--include-seeded]

Env: ``AANYA_RELEASE_FEED_URL`` (override the feed), ``AANYA_RELEASE_CHECK_SECONDS``
(poll interval, default 900), ``AANYA_RELEASE_NOTICES=0`` (disable the watcher).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import threading
import time
import urllib.request
import urllib.parse
from collections.abc import Callable, Iterable
from typing import Any

try:
    import psycopg
except ImportError:  # pragma: no cover - psycopg is a base dependency
    psycopg = None

from . import db
from . import notify

# Source of truth is desktop/main.js ``UPDATE_FEED_URL`` (passed to
# desktop/lib/updater.js as ``feedUrl``). Keep this in sync with it — this is
# the exact URL the desktop updater reads, so "new version" here means "the
# updater can see it".
MANIFEST_URL = (
    "https://aanya-releases-014490262341.s3.ap-south-1.amazonaws.com/desktop/latest.json"
)
# The page ``notify._DOWNLOAD_URL`` points at (that page tracks the current release).
DOWNLOAD_PAGE_URL = "https://doitaanya.com/download"

_USER_AGENT = "aanya-release-notices/1.0 (+https://doitaanya.com)"
_FETCH_TIMEOUT_SECONDS = 10
_MAX_MANIFEST_BYTES = 1_000_000
_DEFAULT_INTERVAL_SECONDS = 900
_MIN_INTERVAL_SECONDS = 60
_STARTUP_DELAY_SECONDS = 20
# Resend's default limit is ~2 requests/second; a burst would 429 and — since
# the claim is already recorded — silently lose those users' mail.
_SEND_GAP_SECONDS = 0.6
_USER_PAGE_SIZE = 100
# The mail has a download button per system, and the Windows and Linux builds
# finish a few minutes after the Mac one. A version is announced once all three
# are published. If one never arrives (its build failed) the mail still goes
# out after this long, counted from when this process first saw the version.
_OTHER_FEEDS = ("latest-win.json", "latest-linux.json")
_HOLD_SECONDS = 45 * 60
_MIN_NUDGE_GAP_SECONDS = 20
_MAX_USER_PAGES = 1000  # runaway guard, ~100k accounts

_VERSION_RE = re.compile(r"[0-9]+(\.[0-9]+)+")

# Addresses that can never receive real mail: reserved/test/internal domains.
# Entries starting with "." match any domain ending in them; the rest match the
# domain itself or any subdomain of it.
_UNDELIVERABLE_DOMAINS = (
    ".local",
    "localhost",
    "example.com",
    "example.org",
    "example.net",
    ".invalid",
    ".test",
    ".internal",
)


def _log(msg: str) -> None:
    print(f"[release-notice] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Feed
# ---------------------------------------------------------------------------

# Injected fetch seam — tests replace this so no real network is ever hit.
# Signature: (url: str, timeout: float) -> dict (parsed manifest); may raise.
_FETCHER: Callable[[str, float], Any] | None = None


def set_fetcher(fn: Callable[[str, float], Any] | None) -> None:
    """Install a fake feed fetcher for tests. ``fn(url, timeout) -> dict``."""
    global _FETCHER
    _FETCHER = fn


def reset_fetcher() -> None:
    """Restore the real urllib fetcher (clear any test injection)."""
    global _FETCHER
    _FETCHER = None


def feed_url() -> str:
    return (os.environ.get("AANYA_RELEASE_FEED_URL") or "").strip() or MANIFEST_URL


def _default_fetch(url: str, timeout: float) -> Any:
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        raise ValueError(f"unsupported feed URL scheme: {url!r}")
    # Explicit non-default User-Agent: S3 has 403'd urllib's default one.
    req = urllib.request.Request(
        url,
        headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(_MAX_MANIFEST_BYTES + 1)
    if len(raw) > _MAX_MANIFEST_BYTES:
        raise ValueError("manifest too large")
    return json.loads(raw.decode("utf-8"))


def fetch_manifest(url: str | None = None, timeout: float = _FETCH_TIMEOUT_SECONDS) -> dict | None:
    """Fetch the release manifest. Never raises — any failure logs one line, returns None."""
    target = url or feed_url()
    try:
        fetch = _FETCHER if _FETCHER is not None else _default_fetch
        data = fetch(target, timeout)
    except Exception as exc:
        _log(f"could not fetch feed {target}: {exc}")
        return None
    if not isinstance(data, dict):
        _log(f"feed {target} did not return a JSON object")
        return None
    return data


def validate_manifest(obj: Any) -> dict | None:
    """Return the manifest if it has everything the desktop updater requires.

    Mirrors the updater / website validators (``version``, ``dmg_url`` over
    https, ``sha256``, a positive finite ``size_bytes``, ``released_at``,
    ``min_macos``) and additionally requires ``version`` to look like a real
    dotted-number version, so a bogus feed can never be emailed out.
    """
    if not isinstance(obj, dict):
        _log("invalid manifest: not a JSON object")
        return None

    def _nonempty_str(field: str) -> bool:
        v = obj.get(field)
        return isinstance(v, str) and bool(v.strip())

    for field in ("version", "sha256", "released_at", "min_macos"):
        if not _nonempty_str(field):
            _log(f"invalid manifest: '{field}' missing or not a non-empty string")
            return None
    dmg_url = obj.get("dmg_url")
    if not isinstance(dmg_url, str) or not dmg_url.startswith("https://"):
        _log("invalid manifest: 'dmg_url' must be an https:// URL")
        return None
    size = obj.get("size_bytes")
    if (
        isinstance(size, bool)
        or not isinstance(size, (int, float))
        or not math.isfinite(size)
        or size <= 0
    ):
        _log("invalid manifest: 'size_bytes' must be a finite number > 0")
        return None
    version = obj["version"]
    # fullmatch, not match(^...$): "$" also matches before a trailing newline.
    if not _VERSION_RE.fullmatch(version):
        _log(f"invalid manifest: 'version' {version!r} does not look like a version")
        return None
    return obj


# ---------------------------------------------------------------------------
# Durable state (Postgres)
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS release_notices (
    version TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    notified_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_count INT NOT NULL DEFAULT 0,
    recipients TEXT DEFAULT '',
    note TEXT DEFAULT ''
);
"""

_COLUMNS = "version, status, notified_at, sent_count, recipients, note"

_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001  # shared across every self-migrating module here

# Last connection failure already reported, so a persistent outage is announced
# once per change rather than on every poll (see schedules/store.py).
_last_failure: str | None = None


def _note_failure(exc: Exception) -> None:
    global _last_failure
    summary = (str(exc).strip().splitlines() or [str(exc)])[0]
    if summary == _last_failure:
        return
    _last_failure = summary
    _log(f"state store unavailable: {summary}")


def _note_success() -> None:
    global _last_failure
    if _last_failure is not None:
        _last_failure = None
        _log("state store is reachable again.")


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
        conn.commit()
        _schema_ready = True


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        _note_failure(RuntimeError("DATABASE_URL is not set"))
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
        _ensure_schema(conn)
        _note_success()
        return conn
    except Exception as exc:
        _note_failure(exc)
        return None


def _row_to_dict(r) -> dict:
    return {
        "version": r[0],
        "status": r[1],
        "notified_at": r[2],
        "sent_count": int(r[3] or 0),
        "recipients": r[4] or "",
        "note": r[5] or "",
    }


class _PgStore:
    """Postgres-backed state. Every method is best-effort (never raises)."""

    def available(self) -> bool:
        conn = _connect()
        if conn is None:
            return False
        conn.close()
        return True

    def get_row(self, version: str) -> dict | None:
        conn = _connect()
        if conn is None:
            return None
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM release_notices WHERE version = %s",
                    (version,),
                )
                r = cur.fetchone()
            return _row_to_dict(r) if r else None
        except Exception as exc:
            _log(f"warning: failed to read state for {version}: {exc}")
            return None
        finally:
            conn.close()

    def claim(
        self, version: str, status: str, note: str = "", replace_seed: bool = False
    ) -> bool:
        """True only if THIS call created (or, with ``replace_seed``, took over
        a ``seed``) row — i.e. the caller now owns the send. A single atomic
        statement, so concurrent claimers cannot both win."""
        conn = _connect()
        if conn is None:
            return False  # fail closed
        try:
            with conn.cursor() as cur:
                if replace_seed:
                    cur.execute(
                        "INSERT INTO release_notices (version, status, note) "
                        "VALUES (%s, %s, %s) "
                        "ON CONFLICT (version) DO UPDATE SET status = EXCLUDED.status, "
                        "note = EXCLUDED.note, notified_at = now() "
                        "WHERE release_notices.status = 'seed' "
                        "RETURNING version",
                        (version, status, note),
                    )
                else:
                    cur.execute(
                        "INSERT INTO release_notices (version, status, note) "
                        "VALUES (%s, %s, %s) "
                        "ON CONFLICT (version) DO NOTHING RETURNING version",
                        (version, status, note),
                    )
                won = cur.fetchone() is not None
            conn.commit()
            return won
        except Exception as exc:
            _log(f"warning: failed to claim {version}: {exc}")
            return False
        finally:
            conn.close()

    def mark_sent(self, version: str, sent_count: int, recipients: str) -> None:
        # Nothing delivered at all is recorded as 'failed', not 'sent', so the
        # state doesn't claim an announcement that never went out.
        status = "sent" if sent_count > 0 else "failed"
        conn = _connect()
        if conn is None:
            return
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE release_notices SET status = %s, sent_count = %s, "
                    "recipients = %s, notified_at = now() WHERE version = %s",
                    (status, int(sent_count), recipients, version),
                )
            conn.commit()
        except Exception as exc:
            _log(f"warning: failed to record result for {version}: {exc}")
        finally:
            conn.close()

    def all_rows(self) -> list[dict]:
        conn = _connect()
        if conn is None:
            return []
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {_COLUMNS} FROM release_notices ORDER BY notified_at, version"
                )
                return [_row_to_dict(r) for r in cur.fetchall()]
        except Exception as exc:
            _log(f"warning: failed to list state: {exc}")
            return []
        finally:
            conn.close()

    def any_rows(self) -> bool:
        conn = _connect()
        if conn is None:
            return True  # fail closed: an unreadable table must never look "empty"
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM release_notices LIMIT 1")
                return cur.fetchone() is not None
        except Exception as exc:
            _log(f"warning: failed to read state: {exc}")
            return True
        finally:
            conn.close()


_STORE: Any = _PgStore()
_DEFAULT_STORE = _STORE


def set_state_store(store) -> None:
    """Install an in-memory state store for tests. It must implement
    ``available/get_row/claim/mark_sent/all_rows/any_rows``."""
    global _STORE
    _STORE = store


def reset_state_store() -> None:
    """Restore the Postgres store (clear any test injection)."""
    global _STORE
    _STORE = _DEFAULT_STORE


def _row_status(row: Any) -> str:
    if isinstance(row, dict):
        return str(row.get("status") or "")
    return str(row or "")


# ---------------------------------------------------------------------------
# Recipients
# ---------------------------------------------------------------------------


def is_deliverable(email: str) -> bool:
    """False for anything that cannot receive real mail (no ``@``, reserved /
    internal domains) or that contains whitespace/control characters."""
    e = (email or "").strip()
    if not e or e.count("@") != 1 or re.search(r"[\s\x00-\x1f\x7f]", e):
        return False
    local, domain = e.split("@")
    domain = domain.lower().rstrip(".")
    if not local or not domain:
        return False
    for bad in _UNDELIVERABLE_DOMAINS:
        if bad.startswith("."):
            if domain.endswith(bad):
                return False
        elif domain == bad or domain.endswith("." + bad):
            return False
    return True


def _active_users() -> list[dict]:
    """Every active account, paginated until a short page."""
    from . import auth_store  # lazy: keep this module importable on its own

    users: list[dict] = []
    offset = 0
    for _ in range(_MAX_USER_PAGES):
        page = auth_store.list_users(limit=_USER_PAGE_SIZE, offset=offset, status="active")
        users.extend(page)
        if len(page) < _USER_PAGE_SIZE:
            break
        offset += _USER_PAGE_SIZE
    return users


def _platforms_by_user(user_ids) -> dict[str, list[str]]:
    """Which systems each person has used the desktop app on (darwin, win32,
    linux), from what their devices reported. Best effort: empty on any
    problem, and the mail then offers every installer."""
    ids = [str(i) for i in user_ids if i]
    if not ids:
        return {}
    try:
        from . import device_history

        seen = device_history.for_users(ids)
    except Exception as exc:  # noqa: BLE001
        _log(f"could not read devices for the download buttons: {exc}")
        return {}
    out: dict[str, list[str]] = {}
    for uid, devices in (seen or {}).items():
        used = sorted({str(d.get("platform") or "").strip().lower() for d in devices} - {""})
        if used:
            out[str(uid)] = used
    return out


def resolve_recipients(extra_to: Iterable[str] = ()) -> list[dict]:
    """Deliverable, case-insensitively de-duplicated recipients: every active
    account plus ``extra_to``. Skipped addresses are logged."""
    users = _active_users()
    systems = _platforms_by_user([u.get("id") for u in users])
    candidates: list[dict] = []
    for u in users:
        c = {"email": (u.get("email") or "").strip(), "display_name": u.get("display_name") or ""}
        used = systems.get(str(u.get("id") or ""))
        if used:
            c["platforms"] = used        # the mail then offers only these installers
        candidates.append(c)
    candidates += [{"email": (e or "").strip(), "display_name": ""} for e in extra_to]

    seen: set[str] = set()
    out: list[dict] = []
    for c in candidates:
        email = c["email"]
        if not is_deliverable(email):
            _log(f"skipping non-deliverable address: {email}")
            continue
        key = email.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

_unavailable_logged = False


def _state_ready() -> bool:
    """Fail-closed gate: no durable state means no sending. Logs once per outage."""
    global _unavailable_logged
    try:
        ok = bool(_STORE.available())
    except Exception:
        ok = False
    if ok:
        _unavailable_logged = False
        return True
    if not _unavailable_logged:
        _unavailable_logged = True
        _log("state store unavailable (DATABASE_URL unset or unreachable) — skipping, nothing sent")
    return False


def notify_version(
    version: str,
    *,
    extra_to: Iterable[str] = (),
    account_name: str | None = None,
    dry_run: bool = False,
    allow_seeded: bool = False,
) -> dict:
    """Email every active account (plus ``extra_to``) about ``version``.

    Claims the version first; only the claimer sends. ``dry_run`` sends nothing
    and changes no state. Never raises.
    """
    try:
        return _notify_version(
            version,
            extra_to=tuple(extra_to),
            account_name=account_name,
            dry_run=dry_run,
            allow_seeded=allow_seeded,
        )
    except Exception as exc:
        _log(f"notify_version({version}) failed: {exc}")
        return {"status": "error", "version": version, "sent": 0, "error": str(exc)}


def _notify_version(
    version: str,
    *,
    extra_to: tuple,
    account_name: str | None,
    dry_run: bool,
    allow_seeded: bool,
) -> dict:
    version = notify._clean_version(version)
    if not _VERSION_RE.fullmatch(version):
        _log(f"refusing to notify: {version!r} does not look like a version")
        return {"status": "invalid_version", "version": version, "sent": 0}
    if not _state_ready():
        return {"status": "state_unavailable", "version": version, "sent": 0}

    def _already(row) -> dict:
        _log(
            f"version {version} already handled (status={_row_status(row)}) "
            "— nothing to send"
        )
        return {
            "status": "already_handled",
            "version": version,
            "sent": 0,
            "row_status": _row_status(row),
        }

    row = _STORE.get_row(version)
    takeover = bool(allow_seeded and row is not None and _row_status(row) == "seed")
    if row is not None and not takeover:
        return _already(row)

    if dry_run:
        recipients = resolve_recipients(extra_to)
        _log(
            f"dry-run: would send version {version} to {len(recipients)} recipient(s): "
            + ", ".join(r["email"] for r in recipients)
        )
        return {"status": "dry_run", "version": version, "sent": 0, "total": len(recipients)}

    note = "operator-triggered over seed" if takeover else "new release"
    if takeover:
        won = _STORE.claim(version, "sent", note, replace_seed=True)
    else:
        won = _STORE.claim(version, "sent", note)
    if not won:
        return _already(_STORE.get_row(version) or "unknown")

    recipients = resolve_recipients(extra_to)
    sent_to: list[str] = []
    for i, r in enumerate(recipients):
        if i:
            time.sleep(_SEND_GAP_SECONDS)
        try:
            res = notify.send_new_version(r, version, account_name=account_name)
        except Exception as exc:  # send_new_version soft-fails, but never trust that
            res = {"ok": False, "error": str(exc)}
        if isinstance(res, dict) and res.get("ok"):
            sent_to.append(r["email"])
            _log(f"{version} -> {r['email']}: ok")
        else:
            why = ""
            if isinstance(res, dict):
                why = str(res.get("reason") or res.get("error") or "")
            _log(f"{version} -> {r['email']}: failed ({why or 'unknown'})")

    _log(f"version {version}: sent {len(sent_to)} of {len(recipients)}")
    _STORE.mark_sent(version, len(sent_to), ",".join(sent_to))
    return {
        "status": "sent" if sent_to else "failed",
        "version": version,
        "sent": len(sent_to),
        "total": len(recipients),
    }


def check_once(*, dry_run: bool = False) -> dict:
    """One pass: fetch + validate the feed and act on its version. Never raises."""
    try:
        return _check_once(dry_run)
    except Exception as exc:
        _log(f"check failed: {exc}")
        return {"status": "error", "sent": 0, "error": str(exc)}


def _check_once(dry_run: bool) -> dict:
    raw = fetch_manifest()
    if raw is None:
        return {"status": "feed_unavailable", "reason": "fetch_failed", "sent": 0}
    manifest = validate_manifest(raw)
    if manifest is None:
        return {"status": "feed_unavailable", "reason": "invalid_manifest", "sent": 0}
    version = manifest["version"]

    if not _state_ready():
        return {"status": "state_unavailable", "version": version, "sent": 0}

    row = _STORE.get_row(version)
    if row is not None:
        _log(
            f"version {version} already handled (status={_row_status(row)}) "
            "— nothing to send"
        )
        return {
            "status": "already_handled",
            "version": version,
            "sent": 0,
            "row_status": _row_status(row),
        }

    if not _STORE.any_rows():
        if dry_run:
            _log(f"dry-run: first run would seed baseline at {version}; no mail sent")
            return {"status": "dry_run", "version": version, "sent": 0, "action": "seed"}
        if _STORE.claim(version, "seed", "first run baseline"):
            _log(f"first run: seeded baseline at {version}; no mail sent")
            return {"status": "seeded", "version": version, "sent": 0}
        _log(f"version {version} already handled (status=unknown) — nothing to send")
        return {"status": "already_handled", "version": version, "sent": 0}

    waiting = _waiting_for(version)
    if waiting:
        first = _first_seen.setdefault(version, time.monotonic())
        held = time.monotonic() - first
        if held < _HOLD_SECONDS:
            _log(f"version {version}: waiting for {', '.join(waiting)} before announcing")
            return {"status": "waiting", "version": version, "sent": 0, "waiting_for": waiting}
        _log(f"version {version}: {', '.join(waiting)} still not published after "
             f"{int(held // 60)} min, announcing anyway")
    _first_seen.pop(version, None)
    return notify_version(version, dry_run=dry_run)


_first_seen: dict[str, float] = {}


def _waiting_for(version: str) -> list[str]:
    """The other systems' feeds that are not at ``version`` yet. Only for the
    standard feed: an overridden feed URL has no sibling feeds to wait on."""
    base = feed_url()
    if not base.endswith("/latest.json"):
        return []
    root = base[: -len("latest.json")]
    waiting = []
    for name in _OTHER_FEEDS:
        m = fetch_manifest(root + name)
        if not isinstance(m, dict) or str(m.get("version") or "").strip() != version:
            waiting.append(name)
    return waiting


_nudge_lock = threading.Lock()
_last_nudge = 0.0


def nudge() -> bool:
    """Check the feed now, in the background, instead of at the next poll.
    Called when the release workflow reports that it finished. It carries no
    data: what is announced is only ever what the published feed says, once,
    so anyone calling it can at most cause one early check. False when a check
    was already asked for moments ago."""
    global _last_nudge
    with _nudge_lock:
        now = time.monotonic()
        if _last_nudge and now - _last_nudge < _MIN_NUDGE_GAP_SECONDS:
            return False
        _last_nudge = now
    threading.Thread(target=check_once, name="release-notice-nudge", daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# Background watcher
# ---------------------------------------------------------------------------

_started = False
_start_lock = threading.Lock()
_stop_event = threading.Event()
_thread: threading.Thread | None = None


def _interval_from_env() -> float:
    raw = (os.environ.get("AANYA_RELEASE_CHECK_SECONDS") or "").strip()
    try:
        value = float(raw) if raw else float(_DEFAULT_INTERVAL_SECONDS)
    except ValueError:
        value = float(_DEFAULT_INTERVAL_SECONDS)
    return max(float(_MIN_INTERVAL_SECONDS), value)


def _watcher_disabled() -> bool:
    if (os.environ.get("AANYA_RELEASE_NOTICES") or "").strip().lower() in (
        "0", "false", "off", "no",
    ):
        return True
    # A test process calling server._startup() must not start a thread that
    # later hits the real feed and the developer's database.
    return "PYTEST_CURRENT_TEST" in os.environ


def start_background(interval: float | None = None, *, force: bool = False) -> None:
    """Start the release watcher once (idempotent). Daemon thread; never raises."""
    global _started, _thread
    try:
        if not force and _watcher_disabled():
            return
        with _start_lock:
            if _started:
                return
            _started = True
            _stop_event.clear()
            period = max(1.0, float(interval)) if interval else _interval_from_env()
            delay = float(_STARTUP_DELAY_SECONDS)

            def _loop() -> None:
                if _stop_event.wait(delay):
                    return
                while not _stop_event.is_set():
                    try:
                        check_once()
                    except Exception as exc:  # check_once already never raises
                        _log(f"watcher tick failed: {exc}")
                    _stop_event.wait(period)

            _thread = threading.Thread(target=_loop, name="release-notice-watcher", daemon=True)
            _thread.start()
    except Exception as exc:
        _log(f"could not start watcher: {exc}")


def stop_background() -> None:
    """Stop the watcher and allow ``start_background`` again (for tests)."""
    global _started, _thread
    _stop_event.set()
    t = _thread
    if t is not None and t is not threading.current_thread():
        t.join(timeout=2.0)
    with _start_lock:
        _started = False
        _thread = None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_status() -> None:
    rows = _STORE.all_rows() if _state_ready() else []
    print("release_notices:")
    if not rows:
        print("  (no rows)")
    for r in rows:
        print(
            f"  {r['version']}  status={r['status']}  sent_count={r['sent_count']}  "
            f"notified_at={r['notified_at']}  note={r['note']!r}"
        )
    try:
        recipients = resolve_recipients()
    except Exception as exc:
        print(f"recipients: unavailable ({exc})")
        return
    print(f"recipients ({len(recipients)}):")
    for r in recipients:
        print(f"  {r['email']}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m orchestrator.release_notices",
        description="Email active users when a new desktop version is published.",
    )
    p.add_argument("--check", action="store_true", help="check the feed once (default)")
    p.add_argument("--dry-run", action="store_true", help="send nothing, change no state")
    p.add_argument("--status", action="store_true", help="print state rows and recipients")
    p.add_argument("--seed-version", metavar="V", help="record V as a baseline, no mail")
    p.add_argument("--notify-version", metavar="V", help="send V's notice now (operator)")
    p.add_argument("--extra-to", action="append", default=[], metavar="EMAIL",
                   help="additional recipient (repeatable) for --notify-version")
    p.add_argument("--include-seeded", action="store_true",
                   help="permit notifying a version whose only row is a seed")
    args = p.parse_args(argv)

    if args.status:
        _print_status()
        return 0

    if args.seed_version:
        v = notify._clean_version(args.seed_version)
        if not _VERSION_RE.fullmatch(v):
            _log(f"refusing to seed: {v!r} does not look like a version")
            return 1
        if not _state_ready():
            return 1
        if args.dry_run:
            _log(f"dry-run: would seed baseline at {v}")
            return 0
        if _STORE.claim(v, "seed", "operator seed"):
            _log(f"seeded baseline at {v}; no mail sent")
            return 0
        _log(f"version {v} already handled — nothing to do")
        return 0

    if args.notify_version:
        res = notify_version(
            args.notify_version,
            extra_to=args.extra_to,
            dry_run=args.dry_run,
            allow_seeded=args.include_seeded,
        )
        return 0 if res.get("status") in ("sent", "dry_run", "already_handled") else 1

    res = check_once(dry_run=args.dry_run)
    return 1 if res.get("status") in ("feed_unavailable", "state_unavailable", "error") else 0


if __name__ == "__main__":
    sys.exit(main())

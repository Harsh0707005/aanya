"""`aanya-server` — aanya as an HTTP service, so she's reachable from a phone
or any device instead of only the machine she's installed on.

Deliberately a thin layer: it authenticates the caller and hands the text to
the SAME `core.run()` every other entry point uses (CLI, voice, chat). No agent
logic lives here — a request through this API behaves exactly like a request
typed into `aanya-chat`, including background tasks, schedules, and memory.

Endpoints:
    GET  /health          — liveness + which capabilities this host has (no auth)
    POST /ask             — {"text": "..."} -> {"answer": "..."}  (the main one)
    POST /ask/stream      — same as /ask, but SSE: live activity lines then answer
    POST /sync            — bidirectional state sync (idle-gated; bearer auth)
    GET  /sync/status     — whether the server is idle enough to sync
    GET  /tasks           — background tasks and their status/results
    GET  /tasks/{id}      — one task
    POST /tasks/{id}/cancel
    WS   /ws              — live activity + task events (replaces polling)
    WS   /device/ws       — app-native outbound device link (desktop Mac)
    GET  /schedules       — scheduled jobs
    GET  /monitors        — aanya's monitors (the watchers system) + scheduled jobs
    GET  /monitors/{id}   — one watcher monitor and its newest events
    POST /monitors/{id}/start|stop|remove — control a watcher (via the daemon)
    POST /monitors/scheduled/{id}/enable|disable|cancel — control a schedule
    POST /monitors/create — {"prompt", "attachments"} -> a background task that
                            sets the monitor up with manage_watchers / schedule_task
    GET  /connectors/apps — Composio apps (sign in, or enter that app's key on Composio's page); ?search=&cursor=&kind=
    GET  /connectors/apps/{slug}             — one app and the caller's status
    POST /connectors/apps/{slug}/connect     — a sign-in link for one more account ({name}) or to reconnect one ({account_id})
    POST /connectors/apps/{slug}/disconnect  — remove one account ({account_id}) or all of them
    POST /connectors/apps/{slug}/accounts/{id}/rename — rename one account ({name})
    GET  /settings/coding-concurrency — max concurrent Cursor/Claude Code agents
    POST /settings/coding-concurrency — update that limit
    GET  /conversations           — list durable chat threads (see chat_api.py)
    POST /conversations           — start a new one
    GET  /conversations/{id}/messages — its exchange history
    POST /transcribe       — push-to-talk: one audio clip in, text out
    POST /speak            — text in, spoken audio (WAV) out; the voice
                             the desktop app's built-in engine plays
    POST /summarize        — full answer text in, short spoken form out.
                             One plain completion. Does not run the agent.
    POST /device/register — the desktop app's SSH bridge registers its tunnel
    POST /device/heartbeat — keep the device marked live (~every 20s)
    GET  /device/list     — currently connected devices
    POST /webhook/github  — GitHub push webhook (HMAC auth, no bearer token)
    POST /webhook/release — desktop release finished: check the release feed now
    GET  /webhook/whatsapp — Meta WhatsApp Cloud API verify handshake
    POST /webhook/whatsapp — Meta WhatsApp Cloud API inbound messages

Auth: a bearer token in `Authorization: Bearer <token>` — either the master
token (AANYA_API_TOKEN, compared in constant time) or a live session token.
This endpoint spends real money per call and can run shell commands. The
guess lockout described below is behind `AANYA_AUTH_LOCKOUT` and is OFF by
default (see docs/auth_lockout.md): with it off nothing ever returns 429 or
`Retry-After` — a wrong/stale token is a plain 401 — at the cost of having no
brute-force protection at all. Set `AANYA_AUTH_LOCKOUT=1` to turn it on. When
on, guessing is rate limited — but only guessing. The credential is validated
FIRST: a valid master/session token is never blocked by, and never even reads,
the lockout state, so an authenticated caller (admin or not) cannot be 429'd.
Only a token that was actually PRESENTED and turned out to be wrong counts as
a failed attempt; after `_MAX_AUTH_FAILURES` of those from one IP, further
invalid tokens from that IP get 429 + `Retry-After` for the cooldown. A request
with no Authorization header at all is not a guess: it gets a plain 401 and
does not count toward the lockout.
"""

import asyncio
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.websockets import WebSocketDisconnect
from pydantic import BaseModel, Field, model_validator

from . import activity, auth_store, coding_concurrency, device_link, inflight, pending_turns, public_surface, turn_inbox, ui, user_input, user_scope, ws_hub
from .autodeploy import DeployQueue, verify_signature
from .core import run as core_run
from . import whatsapp_agent, whatsapp_cloud
from .whatsapp_api import router as whatsapp_router
from .device_registry import registry as device_registry
from .logging_store import (
    get_exchange_trace,
    latest_user_exchange_id,
    merge_exchange_trace,
    update_exchange_trace,
)
from .auth import router as auth_router
from .password_reset import router as password_router
from .github_link import router as github_router
from .admin import router as admin_router
from .waitlist import router as waitlist_router
from . import feedback
from . import push
from . import limits as ask_limits
from .usage_api import router as usage_router
from .logs import router as logs_router
from .chat_api import router as chat_router
from .memory_api import router as memory_router
from .learn.api import router as learn_router
from .listen.api import router as listen_router
from .memory_import.api import router as memory_import_router
from .schedules import store as schedule_store
from .tasks import runner as task_runner
from .tasks.registry import TaskStatus
# The durable monitor/watcher store (Postgres) — read directly by GET
# /monitors below rather than proxied through the watcher daemon. Only
# this store module is imported here: orchestrator/watchers/__init__ and
# manager.py are the daemon's heavier half and stay out of this process.
from .watchers import store as watcher_store

# After this many bad tokens from one IP, block it for the cooldown. Stops
# someone grinding through guesses against a public endpoint.
_MAX_AUTH_FAILURES = 5
_AUTH_LOCKOUT_SECONDS = 900


def _auth_lockout_enabled() -> bool:
    """Whether the auth-failure lockout is on. Read from `AANYA_AUTH_LOCKOUT`
    at CALL time (so it can be flipped without a reload); default OFF. Truthy
    values: 1/true/yes/on."""
    return (os.environ.get("AANYA_AUTH_LOCKOUT") or "").strip().lower() in {"1", "true", "yes", "on"}


_bearer = HTTPBearer(auto_error=False)

_lock = threading.Lock()
_auth_failures: dict[str, list] = defaultdict(list)
_locked_until: dict[str, float] = {}

# In-flight /ask counter — auto-deploy waits until this is zero (and no
# background tasks are active) before pulling, so a deploy never lands mid-answer.
_ask_in_flight = 0
_ask_lock = threading.Lock()


# Per-user view of the same counter: the busy/idle signal live clients
# animate off must be about THAT user's own turns. A process-wide flag told
# every connection whenever any other user's turn started or ended.
_ask_in_flight_by_user: dict[str, int] = defaultdict(int)


def _ask_user_key() -> str:
    return str(user_scope.effective_user_id())


def _ask_enter() -> None:
    global _ask_in_flight
    uid = _ask_user_key()
    with _ask_lock:
        _ask_in_flight += 1
        _ask_in_flight_by_user[uid] += 1
        first = _ask_in_flight_by_user[uid] == 1
    # Edge-triggered: one "busy" when the user's first turn starts, one "idle"
    # when their last one ends — live clients (the desktop office scene)
    # animate aanya off it, so they must not see a flap per overlapping request.
    if first:
        ws_hub.broadcast_aanya(True, user_id=uid)


def _ask_leave() -> None:
    global _ask_in_flight
    uid = _ask_user_key()
    with _ask_lock:
        _ask_in_flight = max(0, _ask_in_flight - 1)
        _ask_in_flight_by_user[uid] = max(0, _ask_in_flight_by_user[uid] - 1)
        last = _ask_in_flight_by_user[uid] == 0
        if last:
            _ask_in_flight_by_user.pop(uid, None)
    if last:
        ws_hub.broadcast_aanya(False, user_id=uid)


def _ask_busy() -> int:
    """In-flight turns for the CURRENT caller (the WS snapshot's busy flag).
    The deploy idle gate uses the process-wide ``_ask_in_flight`` directly."""
    with _ask_lock:
        return _ask_in_flight_by_user.get(_ask_user_key(), 0)


def _ask_busy_total() -> int:
    with _ask_lock:
        return _ask_in_flight


deploy_queue = DeployQueue(
    repo_dir=Path(__file__).resolve().parents[1],
    in_flight=_ask_busy_total,
    active_tasks=lambda: len(task_runner.registry().active()),
)

# Lets a freshly connected /ws client's snapshot say whether aanya is mid-turn.
ws_hub.set_busy_provider(_ask_busy)

# Process start time — this pipeline restarts the process on every deploy
# (see autodeploy.py), so this doubles as "when was this build last
# deployed/restarted", surfaced via /health for the app's "last updated"
# indicator. Captured once at import, not per-request.
_STARTED_AT = datetime.now(timezone.utc).isoformat()


def _git_commit() -> str | None:
    """Short HEAD hash of the deployed checkout, cached after the first read
    (it cannot change without a process restart in this deploy pipeline)."""
    if _git_commit._cache is not None:
        return _git_commit._cache or None
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=5,
        )
        commit = out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        commit = ""
    _git_commit._cache = commit
    return commit or None


_git_commit._cache = None

def _client_ip(request: Request) -> str:
    """Caller's IP. Honours X-Forwarded-For because this runs behind a reverse
    proxy (Caddy) in the deployed setup — without it every caller would look
    like 127.0.0.1 and share one lockout bucket."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _expected_token() -> str:
    return os.environ.get("AANYA_API_TOKEN", "").strip()


def _lockout_remaining(key: str) -> int:
    """Whole seconds left on `key`'s lockout, or 0 if it isn't locked."""
    with _lock:
        until = _locked_until.get(key, 0.0)
        if until:
            left = until - time.monotonic()
            if left > 0:
                return int(left) + 1
    return 0


def _check_lockout(key: str) -> None:
    """Raise 429 if `key` (an IP, or an IP/email login-lockout bucket — see
    auth.py) is currently locked out. Split out of the old `_authenticate` so
    the SAME dict-based lockout mechanism (and the SAME dicts — critical so
    existing tests' `srv._auth_failures.clear()` / `srv._locked_until.clear()`
    keeps clearing every lockout bucket, not just the master-token one) can
    be reused for /auth/login's per-IP and per-email lockout.

    The 429 says why and carries `Retry-After`, so a client (the admin panel)
    can tell the person exactly how long to wait instead of guessing.

    Gated by `AANYA_AUTH_LOCKOUT` (default off): when the flag is falsy this
    returns immediately — no 429 and no `Retry-After`, ever."""
    if not _auth_lockout_enabled():
        return
    left = _lockout_remaining(key)
    if left:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"rate limited: too many invalid token attempts; retry in {left} seconds",
            # Marks this 429 as a sign-in LOCKOUT, so a client can tell it
            # from an ordinary rate-limit/quota 429 (which must never lock).
            headers={"Retry-After": str(left), "X-Aanya-Auth": "locked"},
        )


def _record_auth_failure(key: str) -> None:
    """Count a failed attempt for `key` and lock it once it hits
    `_MAX_AUTH_FAILURES`. Gated by `AANYA_AUTH_LOCKOUT` (default off): when the
    flag is falsy nothing is recorded and no key is ever locked."""
    if not _auth_lockout_enabled():
        return
    now = time.monotonic()
    with _lock:
        failures = [t for t in _auth_failures[key] if now - t < _AUTH_LOCKOUT_SECONDS]
        failures.append(now)
        _auth_failures[key] = failures
        if len(failures) >= _MAX_AUTH_FAILURES:
            _locked_until[key] = now + _AUTH_LOCKOUT_SECONDS
            print(f"[server] locking out {key} after {len(failures)} bad attempts", file=sys.stderr, flush=True)


def _resolve_token(ip: str, supplied: str) -> auth_store.ResolvedUser:
    """Resolve EITHER the legacy master token (-> the built-in owner
    identity) OR a valid, non-revoked, non-expired session token to a
    concrete user. Raises HTTPException on failure — the single place both
    `_authenticate` (kept for every existing `Depends(_require_auth)` call
    site) and the new `_resolved_user` dependency go through, so they can
    never drift apart.

    Order matters: the credential is validated BEFORE the lockout is
    consulted, so a valid token can never be rate limited (the old order
    checked the lockout first, which let strangers hammering a public
    endpoint lock a real admin out of their own panel). Failure behaviour:
      - valid master/session token            -> resolved, lockout never read
      - no valid credential, token env unset  -> 503 ("server misconfigured")
      - no Authorization header at all        -> 401, never counted, never 429
      - a wrong token, IP locked out          -> 429 + Retry-After
      - a wrong token, IP not locked out      -> 401, counted toward lockout
    """
    expected = _expected_token()
    if supplied and expected and secrets.compare_digest(supplied, expected):
        return auth_store.owner_resolved_user()
    if supplied:
        try:
            resolved = auth_store.resolve_session(supplied)
        except auth_store.StoreUnavailable:
            # The account store is down, so we cannot tell whether this
            # session is valid. 503 (try again), never 401 — a 401 makes the
            # desktop app sign the person out over a transient outage.
            raise _auth_store_unavailable()
        if resolved is not None:
            return resolved
    if not expected:
        # Fail closed. An unset token must never mean "no auth required" — that
        # would silently expose a shell-capable endpoint to the whole internet.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="server misconfigured: AANYA_API_TOKEN is not set",
        )
    if not supplied:
        # Not a brute-force attempt — nothing was guessed, so it neither counts
        # toward the lockout nor is refused by it. (Counting these is what let
        # five anonymous requests lock the whole IP out.)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    _check_lockout(ip)
    _record_auth_failure(ip)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="invalid or missing bearer token",
    )


def _auth_store_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="aanya can't check your sign-in right now. Please try again in a moment.",
        headers={"Retry-After": "5"},
    )


_SCOPE_STATE_ATTR = "aanya_scope_uid"
_SCOPE_UNSET = object()


def _check_scope_agrees(request: Request, resolved: auth_store.ResolvedUser) -> None:
    """The scoping middleware and the auth dependency resolve the caller
    separately. If they disagree (the store blipped between the two reads, a
    session expired mid-request, or a token reached one but not the other),
    the route would run with the WRONG identity bound — unbound means "the
    owner". Refuse with 503 instead of ever running like that."""
    bound = getattr(request.state, _SCOPE_STATE_ATTR, _SCOPE_UNSET)
    if bound is _SCOPE_UNSET:
        return  # middleware did not run (direct dependency call in a test)
    if bound is None or str(bound) != str(resolved.user_id):
        print(
            f"[server] warning: auth/scope mismatch on {request.url.path} "
            f"(middleware={bound}, auth={resolved.user_id}); refusing with 503",
            file=sys.stderr,
            flush=True,
        )
        raise _auth_store_unavailable()


def _authenticate(ip: str, supplied: str) -> None:
    """Shared auth for HTTP and WebSocket. Raises HTTPException on failure.
    Kept as a thin wrapper over `_resolve_token` so every existing caller
    (and every existing test) keeps working unchanged."""
    _resolve_token(ip, supplied)


def _supplied_token(request: Request, credentials: HTTPAuthorizationCredentials | None) -> str:
    supplied = credentials.credentials if credentials else ""
    # /files/ is rendered inside <img>/<object>/<iframe> tags, and browsers
    # cannot attach an Authorization header to those element requests. Same
    # tradeoff the WebSocket already makes (_ws_token): accept ?token= for
    # file GETs only, never for API/streaming endpoints.
    if not supplied and request.url.path.startswith("/files/"):
        supplied = (request.query_params.get("token") or "").strip()
    # /logs/* and /admin/logs are SSE streams; the browser EventSource API (and
    # some Electron fetch setups) cannot set an Authorization header on one.
    # Same tradeoff again: ?token= can land in proxy access logs, so the
    # header is preferred and used whenever the client can send it. Scoped to
    # these paths only — every other API/streaming endpoint stays header-only.
    if not supplied and (
        request.url.path.startswith("/logs/") or request.url.path.startswith("/admin/logs")
    ):
        supplied = (request.query_params.get("token") or "").strip()
    # Admin WhatsApp media is rendered in <img>/download links; same ?token
    # tradeoff as /files/ (header preferred, used when the client can send it).
    if not supplied and request.url.path.startswith("/admin/whatsapp/media/"):
        supplied = (request.query_params.get("token") or "").strip()
    return supplied


def _require_auth(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> None:
    ip = _client_ip(request)
    supplied = _supplied_token(request, credentials)
    resolved = _resolve_token(ip, supplied)
    _check_scope_agrees(request, resolved)


def _resolved_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> auth_store.ResolvedUser:
    """Like `_require_auth`, but hands the route the concrete resolved user
    instead of discarding it — for routes that need to know WHO is calling
    (whoami, logout), not just THAT the caller is authorized."""
    ip = _client_ip(request)
    supplied = _supplied_token(request, credentials)
    resolved = _resolve_token(ip, supplied)
    _check_scope_agrees(request, resolved)
    return resolved


def _ws_token(websocket: WebSocket) -> str:
    """Bearer header if present, else ``?token=`` — browsers can't set
    Authorization on the WebSocket constructor, so a browser-based client uses the query
    param. Programmatic clients (tests, other services) can still send the
    header, which we prefer when both are supplied so the token stays out
    of access logs that record the request-target."""
    auth = websocket.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        header = auth.split(" ", 1)[1].strip()
        if header:
            return header
    return (websocket.query_params.get("token") or "").strip()


def headless_excluded_tools(*, assume_no_device: bool = False) -> set[str]:
    """Tools that cannot work on this host, excluded so they fail clearly up
    front instead of erroring confusingly mid-task.

    A server has no screen, so on its own screen_capture is meaningless here.
    Detected via ``device_routing.brain_is_remote()`` — the SAME signal the
    device-routing layer uses to decide whether to send Mac-intended tools
    over the device link — so the two can never drift (AANYA_HEADLESS
    override, else ``sys.platform != "darwin"``). Defined in device_routing
    rather than here so that module stays free of a server.py import cycle.

    But a connected Mac CAN carry screen_capture (it captures there and ships
    the pixels up for analysis on the brain), so it is stripped ONLY when the
    brain is remote AND no live device for the CURRENT user
    (``user_scope.effective_user_id()``) can carry the real registered tool.
    Cheap (an in-memory registry read) and it never raises: any failure
    defaults to the old behaviour — exclude it.

    ``assume_no_device=True`` skips the device lookup and reports the
    no-device answer. ``/health`` uses it: that endpoint is unauthenticated and
    has no user context, so it must not (and cannot) say anything about one
    user's devices; it reports what this HOST can do on its own.
    """
    from .device_routing import brain_is_remote

    if not brain_is_remote():
        return set()
    try:
        from .tools import registry as _tool_registry

        device_tools = {
            name for name, t in _tool_registry._REGISTRY.items()
            if getattr(t, "runs_on", "") == "device"
        } or {"screen_capture"}
    except Exception:
        return {"screen_capture"}  # fail safe to the old behaviour

    # No connected device for this user → NONE of the Mac tools can work, so
    # exclude them all. That's what keeps a WhatsApp/server turn from ever
    # offering "connect your Mac" for a tool it can't reach (e.g. view_image on
    # an image the user sent — it's already described server-side). /health has
    # no user context (assume_no_device) and reports the same no-device answer.
    if assume_no_device:
        return device_tools
    try:
        from . import device_routing
        from .device_registry import registry as _device_registry

        live = _device_registry.list_live(str(user_scope.effective_user_id()))
        if not live:
            return device_tools
        # A device IS connected — keep the existing narrow behaviour (device
        # routing carries Mac tools to it; only strip screen_capture if no live
        # device can carry it), so a connected Mac's tools aren't over-excluded.
        tool = _tool_registry._REGISTRY.get("screen_capture")
        if tool is not None and any(device_routing.device_can_carry(d, tool) for d in live):
            return set()
    except Exception:
        return device_tools
    return {"screen_capture"}


class AttachmentMeta(BaseModel):
    id: str = ""
    filename: str = ""
    content_type: str = ""
    size: int = 0
    path: str = ""


def _note_timezone(tz) -> None:
    if not tz:
        return
    try:
        from . import initiative

        initiative.note_timezone(tz)
    except Exception:  # noqa: BLE001
        pass


class AskRequest(BaseModel):
    text: str = Field(default="", description="What to ask aanya.")
    # The desktop app sets this for spoken turns so the brain loads the voice
    # system-prompt addendum — brief spoken-style replies. Defaults False so
    # typed turns and plain API callers are unchanged.
    voice: bool = False
    # Set by the desktop app once it has created/selected a
    # durable thread via POST /conversations. Optional and additive: callers
    # that never send it (WhatsApp, curl) behave
    # exactly as before — core.run's own conversation_id default is None.
    conversation_id: str | None = None
    # What kind of screen is asking. The phone app sends "phone", which asks
    # for a reply short enough to skim (client_surface.py). Omitted = unchanged.
    client: str | None = None
    tz: str | None = None  # the device's IANA time zone
    # Set when this text replaces an earlier message of the conversation (the
    # id of that message's exchange): a new version starts from the turn
    # before it. Omitted = a normal new message.
    edit_of: int | None = None
    # Uploaded file metadata from POST /upload — injected into the prompt by
    # attachments.augment_query() before core.run(). Omitted/empty = unchanged.
    attachments: list[AttachmentMeta] = Field(default_factory=list)
    # The device-side screen_context card (docs/screen-context-card.md),
    # attached only when the device's own gate decided the utterance might be
    # about the screen. Optional and additive — a caller that never sends it
    # (every existing client, today) behaves byte-for-byte as before; see
    # orchestrator/screen_context.py + docs/screen-context-brain.md.
    screen_context: dict | None = None
    # Voice screen-snip fast path (orchestrator/screen_snip.py): ONE annotated
    # screenshot instead of a card. Sent INSTEAD of screen_context, never both.
    screen_snip: dict | None = None

    @model_validator(mode="after")
    def _text_or_attachments(self) -> "AskRequest":
        if not (self.text or "").strip() and not self.attachments:
            raise ValueError("text or attachments required")
        return self


def _query_from_payload(payload: AskRequest) -> str:
    from .attachments import augment_query

    metas = [a.model_dump() for a in payload.attachments]
    return augment_query(payload.text, metas)


@dataclass
class _NoScreenContextOutcome:
    """Stand-in for `screen_context.ScreenContextOutcome` used only when a
    request carries no screen_context card, so the no-card path (the
    overwhelming majority of /ask calls) never imports that module. Mirrors
    the attributes callers in this file actually read (`signal`,
    `candidates`, `exclude_tools`). `signal` and `candidates` are always
    None here since there's no card; `exclude_tools` stays None so a
    card-less request adds nothing to the tool exclusion set."""

    augmented_text: str
    signal: str | None = None
    candidates: list[dict] | None = None
    exclude_tools: set[str] | None = None


def _augmented_query_and_screen_outcome(payload: AskRequest):
    """(query, ScreenContextOutcome) — the ONLY place /ask and /ask/stream
    touch screen_context, so both endpoints share one behaviour. When
    ``payload.screen_context`` is None this does the exact same thing
    ``_query_from_payload`` alone would: no import, no extra work, no
    behaviour change for the overwhelming majority of turns that carry no
    card at all. ``orchestrator.screen_context`` is only ever imported below
    when a card is actually present — never for a plain /ask call.
    """
    text = _query_from_payload(payload)
    if payload.screen_snip is not None:
        from . import screen_snip

        snip = screen_snip.validate(payload.screen_snip) if screen_snip.enabled() else None
        if snip is not None:
            outcome = screen_snip.handle(text, snip, conversation_id=payload.conversation_id)
            return outcome.augmented_text, outcome
    if payload.screen_context is None:
        return text, _NoScreenContextOutcome(augmented_text=text)

    from .screen_context import handle_screen_context

    outcome = handle_screen_context(text, payload.screen_context, conversation_id=payload.conversation_id)
    return outcome.augmented_text, outcome


def _persist_user_attachments(exchange_id: int | None, payload: AskRequest) -> None:
    """Remember inbound uploads on the exchange so a conversation reload can
    show the attachment card (filename / thumbnail) without re-injecting the
    vision description into the user bubble."""
    if not exchange_id or not payload.attachments:
        return
    from .attachments import public_attachment_meta

    metas = [public_attachment_meta(a.model_dump()) for a in payload.attachments]
    merge_exchange_trace(exchange_id, {"user_attachments": metas})


class AskResponse(BaseModel):
    answer: str
    attachments: list[dict] = Field(default_factory=list)
    # Voice only. The spoken form of `answer`. Omitted when unset so a
    # text caller sees the same JSON as before.
    spoken: str | None = None
    # Voice only. A few-words label for a small on-screen indicator (the
    # desktop notch), from the same second pass that produces `spoken`.
    # Omitted when unset so a text caller sees the same JSON as before.
    display: str | None = None
    # Screen-context signal (orchestrator/screen_context.py), present only
    # when the request carried a screen_context card: "not_screen_related",
    # "resolved", "ambiguous", or "need_frames" — see
    # docs/screen-context-brain.md. Omitted (None) whenever no card was sent,
    # so a request with no card gets byte-identical JSON to before this field
    # existed.
    screen_context_signal: str | None = None
    screen_context_candidates: list[dict] | None = None
    # Snip fast path only: {"model": ms, "total": ms} of the vision call.
    screen_snip_ms: dict | None = None


class CodingConcurrencyRequest(BaseModel):
    limit: int = Field(..., ge=0, description="Optional ceiling on concurrent Cursor/Claude Code agents; 0 removes it (live machine capacity decides).")


app = FastAPI(title="aanya", docs_url=None, redoc_url=None, openapi_url=None)


_NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


@app.middleware("http")
async def _cache_control_middleware(request: Request, call_next):
    """Every response is uncacheable — static shell, API, errors, everything."""
    response = await call_next(request)
    for key, value in _NO_CACHE_HEADERS.items():
        response.headers[key] = value
    return response


def _bearer_from_request(request: Request) -> str:
    """Same token-extraction rules as `_supplied_token`, but reading straight
    off the raw request instead of FastAPI's `Depends(HTTPBearer)` — plain
    ASGI middleware runs before dependency injection, so it has no
    `credentials` object to work from."""
    auth = request.headers.get("authorization", "")
    supplied = ""
    if auth.lower().startswith("bearer "):
        supplied = auth.split(" ", 1)[1].strip()
    path = request.url.path
    if not supplied and (
        path.startswith("/files/") or path.startswith("/logs/") or path.startswith("/admin/logs")
    ):
        supplied = (request.query_params.get("token") or "").strip()
    return supplied


@app.middleware("http")
async def _user_scope_middleware(request: Request, call_next):
    """Binds this request's resolved user to `user_scope`'s contextvar for
    its whole duration, so per-user stores (memories, conversations, ...)
    scope correctly from a sync route handler's own thread.

    Verified directly (empirically, not assumed) that a contextvar set here
    — in ASGI middleware, which wraps the request as one continuous async
    call — DOES propagate into a `def` (sync) route handler's own worker
    thread, whereas setting it inside a plain `Depends(...)` dependency does
    NOT (FastAPI resolves dependencies and calls the endpoint as two
    SEPARATE `anyio.to_thread.run_sync` calls, each starting from its own
    copy of the context). A route that spawns its OWN new `threading.Thread`
    (e.g. /ask/stream's background worker) is one hop further removed and
    must re-bind explicitly inside that thread — see user_scope.py.

    Deliberately non-raising and NEVER records a lockout failure (that stays
    the exclusive job of `_resolve_token`/the real auth dependencies) — runs
    on every request, including unauthenticated ones (/health, the static
    the GitHub webhook), where it just leaves the context unbound
    (falls back to the owner, exactly like every non-HTTP entry point).
    """
    from starlette.concurrency import run_in_threadpool

    supplied = _bearer_from_request(request)
    resolved: auth_store.ResolvedUser | None = None
    if supplied:
        expected = _expected_token()
        if expected and secrets.compare_digest(supplied, expected):
            resolved = auth_store.owner_resolved_user()
        else:
            # Only a genuine unknown/session token pays a DB round trip —
            # the master-token hot path (the only thing production uses
            # today) never does.
            try:
                resolved = await run_in_threadpool(auth_store.resolve_session, supplied)
            except auth_store.StoreUnavailable:
                # Leave unbound; the route's own auth dependency hits the same
                # outage and answers 503 (and _check_scope_agrees refuses any
                # route that would otherwise run unbound = as the owner).
                resolved = None
    setattr(request.state, _SCOPE_STATE_ATTR, resolved.user_id if resolved else None)
    token = user_scope.set_current_user_id(resolved.user_id if resolved else None)
    # Which of the person's devices is asking (origin_device.py).
    from . import origin_device

    origin_token = origin_device.set_current(request.headers.get(origin_device.HEADER))
    try:
        return await call_next(request)
    finally:
        origin_device.reset(origin_token)
        user_scope.reset_current_user_id(token)


app.include_router(chat_router, dependencies=[Depends(_require_auth)])
# Bring memory over from another assistant (/memory/imports). Same auth.
app.include_router(memory_import_router, dependencies=[Depends(_require_auth)])
app.include_router(memory_router, dependencies=[Depends(_require_auth)])
# aanya's own initiative: interests and self-started look-ups (/initiative). Same auth.
from .initiative_api import router as initiative_router  # noqa: E402

app.include_router(initiative_router, dependencies=[Depends(_require_auth)])
# Learn mode (teach by demonstration): upload / list / delete recordings. Same auth.
app.include_router(learn_router, dependencies=[Depends(_require_auth)])
app.include_router(listen_router, dependencies=[Depends(_require_auth)])
# WhatsApp number linking (desktop app): link/unlink this account's number.
# Same bearer auth as the chat API router — the caller is linked to whoever is
# signed in. (The inbound WhatsApp webhook itself is separate and unauthed.)
app.include_router(whatsapp_router, dependencies=[Depends(_require_auth)])

# No blanket auth dependency here, unlike chat_router above — signup/login
# must be reachable with no token at all, and logout/whoami need the
# concrete resolved user, so each route in auth.py applies its own auth
# requirement (or none) individually.
app.include_router(auth_router)
app.include_router(password_router)
# Per-user GitHub access (github_link.py): /github/callback is reached by the
# browser straight from GitHub with no bearer token, so this router applies its
# own auth per route too.
app.include_router(github_router)
# Admin user-approval endpoints — admin.py applies its own per-route auth
# (owner/master token OR an is_admin session).
app.include_router(admin_router)
# Public join (rate-limited, no auth) + admin-only list; see waitlist.py.
app.include_router(waitlist_router)
# Help and feedback: the person's own messages (auth) + the admin inbox; see feedback.py.
app.include_router(feedback.router)
app.include_router(feedback.user_routes(_require_auth))
# Phone notifications: the app registers its device token here; see push.py.
app.include_router(push.user_routes(_require_auth))
# Per-user quota / worker-slot visibility (/usage, /admin/usage) and the 429
# handlers for rate-limit + quota refusals (production only — see limits.py).
app.include_router(usage_router)
ask_limits.install(app)
# Command-log endpoints (/logs/*, /admin/logs*). Per-route auth on purpose —
# NO blanket _require_auth dependency, exactly like admin_router — so the
# 401 (anonymous) vs 403 (signed-in non-admin, scope=server) distinction is
# preserved and ?token= streams work. logs.py enforces the scope authz.
app.include_router(logs_router)
# Machines running aanya's agent: install files and the join-code exchange.
# Public by design (a new server has no account); the join code is the gate.
from .device_agent_api import router as device_agent_router  # noqa: E402

app.include_router(device_agent_router)

# CORS for the marketing site (doitaanya.com) calling /auth/* cross-origin.
# Registered LAST via add_middleware so it sits OUTERMOST: Starlette's
# add_middleware inserts at the front of the stack, and the last insertion
# becomes the outermost wrapper. That lets OPTIONS preflight short-circuit
# here (204/200 + Access-Control-* headers) without hitting auth lockout
# or needing a bearer token. Origins are an exact allow-list — never "*".
# Does not weaken _require_auth / _resolve_token / the master-token path.
# api.doitaanya.com: covers the API host used as a page origin. Desktop app
# requests come from Electron's main process and carry NO Origin header, so
# CORS never gates them.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://doitaanya.com",
        "https://www.doitaanya.com",
        "https://api.doitaanya.com",
    ],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    # The website (a different origin) reads Retry-After off a 429 to tell the
    # person how long to wait; browsers hide it from fetch() unless exposed.
    expose_headers=["Retry-After", "X-Aanya-Auth"],
)


# FastAPI/Starlette run every sync (`def`, not `async def`) route handler —
# and, for /ask/stream, every poll of its generator (see _SSE_COMMENT above)
# — via anyio's worker threadpool, whose default capacity is only 40 tokens
# process-wide. Several long-lived SSE streams (one per open app window/device
# with an active background task) plus ordinary sync endpoints all draw from
# that SAME pool, so raise it well above what this personal-scale server
# would ever need concurrently. Must run inside a live event loop (that's
# what current_default_thread_limiter() needs to resolve the right backend),
# so this lives in the async startup hook, not module import time.
_THREAD_POOL_CAPACITY = 200


@app.on_event("startup")
async def _startup() -> None:
    import anyio.to_thread

    anyio.to_thread.current_default_thread_limiter().total_tokens = _THREAD_POOL_CAPACITY
    # VOICE_STT_ENGINE=apple: build/start the on-device speech helper now so the first
    # spoken command does not pay for it. A no-op unless that flag is set on a Mac.
    try:
        from .voice import stt_apple

        stt_apple.warm_in_background()
    except Exception:
        pass
    # Production only (a no-op in dev): give every non-owner caller their own
    # view of integration credentials — see orchestrator/credentials.py.
    try:
        from . import credentials as _credentials

        _credentials.install_isolation()
    except Exception as exc:
        print(f"[server] credential isolation failed to install: {exc}", file=sys.stderr, flush=True)
        raise
    try:
        from . import command_log

        command_log.info("aanya-server started")
    except Exception:
        pass

    try:
        from . import deployment as _deployment

        if _deployment.is_production():
            from . import credentials as _cr, db as _db

            warnings = []
            if not os.environ.get("AANYA_VAULT_KEY"):
                warnings.append("AANYA_VAULT_KEY is not set — non-owner users cannot store integration credentials")
            if not os.environ.get("DATABASE_URL"):
                warnings.append("DATABASE_URL is not set")
            from . import device_routing as _dr

            print(
                "[server] deployment=production (shared multi-user): tools that act on the server are "
                f"owner-only, credentials isolated per user, quotas/limits on; db pool {_db.pool_settings()}"
                + ("".join(f"\n[server] WARNING: {w}" for w in warnings)),
                file=sys.stderr, flush=True,
            )
        else:
            print("[server] deployment=dev (single-user: nothing metered or isolated)", file=sys.stderr, flush=True)
    except Exception as exc:
        print(f"[server] could not report deployment mode: {exc}", file=sys.stderr, flush=True)
    try:
        # A learn session that was mid-processing when the previous process
        # died would otherwise say "processing" forever (and refuse reprocess).
        from .learn import store as _learn_store

        n = await anyio.to_thread.run_sync(_learn_store.mark_interrupted)
        if n:
            print(f"[server] marked {n} interrupted learn session(s) as failed", file=sys.stderr, flush=True)
    except Exception as exc:
        print(f"[server] learn-session sweep failed: {exc}", file=sys.stderr, flush=True)
    try:
        # A conversation aanya was listening to when the app or this process
        # went away still gets its transcript, notes and recording.
        from .listen import process as _listen_process

        n = await anyio.to_thread.run_sync(_listen_process.resume_unfinished)
        if n:
            print(f"[server] finishing {n} conversation(s) left half done", file=sys.stderr, flush=True)
    except Exception as exc:
        print(f"[server] listen sweep failed: {exc}", file=sys.stderr, flush=True)
    try:
        # Shared global know-how (production): load the reviewed seed into
        # its table and embed new items. Background, so a slow embedding call
        # never delays the server coming up; until it finishes, aanya simply
        # runs without the shared block.
        from . import global_memory as _global_memory

        if _global_memory.enabled():
            def _sync_global() -> None:
                stats = _global_memory.sync_from_seed()
                print(f"[server] global memory synced: {stats}", file=sys.stderr, flush=True)

            threading.Thread(target=_sync_global, name="global-memory-sync", daemon=True).start()
    except Exception as exc:
        print(f"[server] global memory sync failed to start: {exc}", file=sys.stderr, flush=True)
    try:
        # Composio's app catalog is the same for every user: fetch it once in
        # the background so the Connectors tab's first open is fast.
        from . import composio_link

        if composio_link.configured():
            def _warm_composio() -> None:
                try:
                    n = len(composio_link.catalog())
                    print(f"[server] composio catalog cached: {n} apps", file=sys.stderr, flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"[server] composio catalog warm failed: {exc}", file=sys.stderr, flush=True)

            threading.Thread(target=_warm_composio, name="composio-catalog", daemon=True).start()
    except Exception as exc:
        print(f"[server] composio catalog warm failed to start: {exc}", file=sys.stderr, flush=True)
    # Route inbound WhatsApp messages (for linked accounts) through the brain,
    # and forward background-task progress back over WhatsApp. Idempotent; a
    # no-op reply path unless WhatsApp is configured + a number is linked.
    try:
        whatsapp_agent.register()
    except Exception as exc:  # noqa: BLE001
        print(f"[server] whatsapp agent failed to register: {exc}", file=sys.stderr, flush=True)
    deploy_queue.start_watcher()
    result = deploy_queue.startup_recovery()
    print(f"[server] autodeploy startup_recovery: {result}", file=sys.stderr, flush=True)
    try:
        from . import release_notices

        release_notices.start_background()
    except Exception as exc:
        print(f"[server] release-notice watcher failed to start: {exc}", file=sys.stderr, flush=True)


@app.get("/health")
def health() -> dict:
    """Unauthenticated liveness check — deliberately leaks nothing sensitive
    (no token state, no memory contents), just enough to see the process is up
    and which capabilities this host has."""
    return {
        "status": "ok",
        "platform": sys.platform,
        "deployment": __import__("orchestrator.deployment", fromlist=["mode"]).mode(),
        "excluded_tools": sorted(headless_excluded_tools(assume_no_device=True)),
        "database": bool(os.environ.get("DATABASE_URL")),
        "started_at": _STARTED_AT,
        "commit": _git_commit(),
    }


@app.get("/sync/status", dependencies=[Depends(_require_auth)])
def sync_status() -> dict:
    """Whether the server is idle enough to accept a state sync.

    Reuses the same idle gate as auto-deploy: no /ask in flight and no
    active background tasks.
    """
    return {"ok": True, "idle": deploy_queue.is_idle()}


@app.post("/sync", dependencies=[Depends(_require_auth)])
async def sync_state(request: Request) -> dict:
    """Bidirectional incremental sync of long-term Postgres state.

    Idle-gated via ``deploy_queue.is_idle()`` — returns 409 when busy so the
    client can retry later without hammering. Auth is the same bearer token
    as every other endpoint. Never deletes rows (copy/merge only).
    """
    from .state_sync import handle_sync_request

    # Owner-only. state_sync replicates whole tables BY NAME with no per-user
    # filtering anywhere in its pull/push path (see its _DEFAULT_TABLES), so
    # any authenticated non-owner reaching this route receives the owner's
    # entire memory/conversation history. Scoping the sync protocol per user
    # is a real design change; restricting the channel to the owner identity
    # is the correct minimal close. The master token (the only caller
    # production uses) resolves to the owner, so nothing changes for the real
    # user, while a session token belonging to anyone else is refused.
    if not user_scope.is_owner(user_scope.effective_user_id()):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="state sync is owner-only",
        )

    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid JSON body",
        ) from exc
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid JSON body",
        )

    code, payload = handle_sync_request(body, is_idle=deploy_queue.is_idle())
    if code == 409:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=payload if isinstance(payload, dict) else {"error": "busy"},
        )
    if code >= 400:
        raise HTTPException(status_code=code, detail=payload)
    return payload


class SpeakRequest(BaseModel):
    text: str = Field(default="", description="What aanya should say.")
    # Optional delivery steering (tone/emotion/pronunciation), same meaning as
    # voice/tts.speak(instructions=...). Omitted = the shared default voice.
    instructions: str | None = None


def _spoken_and_display_for_voice(payload: AskRequest, answer: str) -> tuple[str | None, str | None]:
    """The spoken and display channels for a voice answer.

    There is NO second model pass any more: the voice prompt already makes the
    answer short enough to say aloud, so the client speaks the answer text as
    is (markdown is stripped at synthesis) and the notch label is cut from it
    deterministically. ``spoken`` is None for a short answer (clients then speak
    the full text) and a capped few-sentence version for a long one. Set AANYA_SPOKEN_PASS=1 to bring the old pass
    back (one extra model call that rewrites the answer into spoken form).
    Text callers get nothing.
    """
    if not payload.voice:
        return None, None
    from . import stage_log
    from .spoken import _fit_display, spoken_and_display

    if (os.environ.get("AANYA_SPOKEN_PASS") or "").strip().lower() not in ("1", "true", "yes", "on"):
        from .spoken import cap_for_speech

        return cap_for_speech(answer), (_fit_display(answer) or None)

    _t0 = time.monotonic()
    out = spoken_and_display(answer, kind="answer")
    stage_log.emit("spoken form done", f"{len(answer)} chars → {len(out[0] or '')} chars", (time.monotonic() - _t0) * 1000)
    return out


@app.post(
    "/ask",
    response_model=AskResponse,
    response_model_exclude_none=True,
    dependencies=[Depends(_require_auth)],
)
def ask(payload: AskRequest) -> AskResponse:
    """Run one request through the normal agent loop.

    Defined with `def` (not `async def`) on purpose: core_run blocks for
    seconds-to-minutes, and FastAPI runs sync endpoints in a threadpool, so a
    slow request never stalls the event loop or other callers.

    manager=True so heavy work is dispatched to a background task and this
    returns promptly with an acknowledgement — the caller can then poll /tasks
    rather than holding an HTTP connection open for minutes.
    """
    # Production: per-user rate / in-flight / daily-quota admission, raising
    # 429 + Retry-After BEFORE any side effect. A no-op ticket in dev.
    _check_conversation_not_foreign(payload.conversation_id)
    _apply_edit(payload)
    ask_ticket = ask_limits.admit()
    _ask_enter()
    inflight.begin(payload.conversation_id)
    # Durable "sent, not yet answered" marker: survives the process dying
    # mid-turn so the question is not lost (see pending_turns.py).
    pending_turns.clear_stale(payload.conversation_id)
    user_input.supersede(payload.conversation_id)
    pending_id = pending_turns.begin(payload.conversation_id, payload.text)
    try:
        query, screen_outcome = _augmented_query_and_screen_outcome(payload)
        try:
            answer = getattr(screen_outcome, "answer", None)
            if answer is None:
                from . import client_surface
                surface_token = client_surface.set_current(payload.client)
                _note_timezone(payload.tz)
                try:
                    answer = core_run(
                        query,
                        manager=True,
                        voice=payload.voice,
                        source="api",
                        exclude_tools=headless_excluded_tools() | (getattr(screen_outcome, "exclude_tools", None) or set()),
                        conversation_id=payload.conversation_id,
                    )
                finally:
                    client_surface.reset(surface_token)
        except Exception as exc:
            # Log the exception type/message only — never the caller's token
            # (it isn't in scope here) or the full request body.
            print(f"[server] /ask failed: {exc}", file=sys.stderr, flush=True)
            from . import user_errors

            detail = f"agent error: {exc}" if user_errors.shows_details() else user_errors.for_caller(exc)
            raise HTTPException(status_code=500, detail=detail) from exc
        # A send_file call this turn (foreground only — a dispatched
        # background task's attachments surface on conversation reload
        # instead, via chat_api.format_chat_messages' tasks_store catch-up) is
        # already merged onto the exchange's trace by core.run() itself;
        # surface it here so the caller doesn't have to reload to see it.
        files: list[dict] = []
        if payload.conversation_id:
            exchange_id = latest_user_exchange_id(payload.conversation_id)
            _persist_user_attachments(exchange_id, payload)
            files = get_exchange_trace(exchange_id).get("attachments") or []
        if public_surface.should_scrub():
            answer = public_surface.scrub_answer(answer, asked=payload.text)
        spoken, display = _spoken_and_display_for_voice(payload, answer)
        return AskResponse(
            answer=answer,
            attachments=files,
            spoken=spoken,
            display=display,
            screen_context_signal=screen_outcome.signal,
            screen_context_candidates=screen_outcome.candidates,
            screen_snip_ms=getattr(screen_outcome, "ms", None),
        )
    finally:
        pending_turns.end(pending_id)
        inflight.end(payload.conversation_id)
        _ask_leave()
        ask_ticket.release()


@app.post("/speak", dependencies=[Depends(_require_auth)])
def speak(payload: SpeakRequest) -> Response:
    """Text in, spoken audio out — the TTS half of voice, done by the brain.

    Exists so the DESKTOP APP can speak without shipping an API key: the app
    has a bearer token and the brain has OPENAI_API_KEY. It deliberately calls
    the very same `voice.tts.synthesize_wav_bytes()` the local voice loop uses,
    so the app's voice is the identical model/voice/instructions — not a second
    implementation that might drift.

    Deliberately does NOT run the agent: the client sends the answer text from
    /ask (or /ask/stream) here, exactly as it would play it anyway.

    Sync `def` on purpose: synthesis takes a second or two and FastAPI runs
    sync endpoints in a threadpool, so TTS never blocks the event loop.
    Returns raw audio/wav (24 kHz mono PCM16) rather than JSON+base64 — the
    desktop client plays the bytes directly, and base64 would inflate them 33%.
    """
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="empty text — nothing to speak")

    from .voice import tts

    from . import stage_log

    _t0 = time.monotonic()
    try:
        data = tts.synthesize_wav_bytes(text, payload.instructions)
        stage_log.emit("speech synthesis done", f"{tts.engine_label()} · {len(text)} chars", (time.monotonic() - _t0) * 1000)
    except Exception as exc:
        # Mirror /transcribe: a missing key is a configuration problem (503),
        # anything else about the call itself is an upstream failure (502).
        detail = str(exc)
        code = 503 if ("OPENAI_API_KEY" in detail or "ELEVEN_LABS_API_KEY" in detail) else 502
        print(f"[server] /speak failed: {detail}", file=sys.stderr, flush=True)
        from . import user_errors

        shown = (
            f"speech synthesis failed: {detail}"
            if user_errors.shows_details()
            else user_errors.SPEECH
        )
        raise HTTPException(status_code=code, detail=shown) from exc

    if not data:
        raise HTTPException(status_code=503, detail="speech synthesis produced no audio")
    return Response(
        content=data,
        media_type="audio/wav",
        headers={"Cache-Control": "no-store"},
    )


class SummarizeRequest(BaseModel):
    text: str = ""
    kind: str = "answer"
    title: str = ""


class SummarizeResponse(BaseModel):
    spoken: str | None = None
    # A few-words label for a small on-screen indicator, from the same
    # completion that produces `spoken`. Omitted when unset (exclude_none).
    display: str | None = None


class InjectRequest(BaseModel):
    conversation_id: str = Field(description="The conversation whose running turn should hear this.")
    text: str = Field(description="What the user added mid-turn.")


def _take_interjections(token, result: dict) -> list[str]:
    """Drain what the person added mid-turn, and remember it so the exchange
    shows those messages after a reload, in the order they were sent."""
    texts = turn_inbox.drain(token)
    if texts:
        result.setdefault("interjections", []).extend(texts)
    return texts


@app.post("/ask/inject", dependencies=[Depends(_require_auth)])
def ask_inject(payload: InjectRequest) -> dict:
    """Add to a turn that is still running instead of starting a competing one.

    ``queued: true`` means the running answer will read it before its next step.
    ``queued: false`` means nothing is running for that conversation (or the turn
    has no agent loop, e.g. a screen-snip answer): send it as a normal /ask/stream
    turn instead. Text left unread when the run ends comes back on that run's
    answer event as ``unconsumed``.
    """
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="empty text")
    queued = turn_inbox.post(payload.conversation_id, text, user_scope.current_user_id())
    try:
        from . import stage_log

        stage_log.emit("interjection", "added to the running turn" if queued else "no turn running — send as a new turn")
    except Exception:
        pass
    return {"queued": queued}


@app.post("/summarize", dependencies=[Depends(_require_auth)])
def summarize_for_speech(payload: SummarizeRequest) -> SummarizeResponse:
    """Short spoken form + display label of text the client already has in full.

    Used when the desktop consolidates a finished background task and needs
    something to say (and a short label to show). Same `spoken_and_display`
    as the voice answer event — one completion, both forms. This does not run
    the agent, dispatch a worker, or write the conversation. An unavailable
    summary is ``{"spoken": null, "display": null}`` so the client can fall
    back to its deterministic announcement.
    """
    from .spoken import spoken_and_display

    kind = payload.kind if payload.kind in ("answer", "completion") else "answer"
    spoken, display = spoken_and_display(
        payload.text or "",
        kind=kind,
        context=payload.title or "",
    )
    return SummarizeResponse(spoken=spoken, display=display)


# How long after the answer we keep the SSE connection open so background
# tasks spawned by this request can still stream their progress. Bounded so
# a stuck worker can't pin a client forever; the client also returns as
# soon as it sees the answer event and keeps reading in the background.
_STREAM_TAIL_SECONDS = 2700  # 45 min — same order as reload max_defer

# `generate()` below polls its queue with a 1s timeout. On a `queue.Empty`
# tick it used to just `continue` — looping silently inside the SAME call to
# `next()` for as long as nothing happened, sometimes for the entire
# multi-minute tail. Because a sync generator's `next()` runs via
# `anyio.to_thread.run_sync` (FastAPI/Starlette's threadpool), THAT call
# holds one of the process's limited worker-thread tokens (anyio's default
# is 40 — confirmed via `anyio.to_thread.current_default_thread_limiter()`)
# for its entire duration. A silent multi-minute `next()` call therefore
# pins a thread the whole time, starving every OTHER sync endpoint sharing
# the same pool (/conversations, /tasks, /ask, ...) — exactly the "hangs
# conversation listing while a background task streams" symptom. Yielding a
# harmless SSE comment on every idle tick instead makes `next()` return
# every ~1s, releasing the thread token back to the pool between polls, and
# also keeps real bytes moving over the wire so an idle-connection timeout
# somewhere in the path (mobile NAT, a proxy) can't silently kill the stream
# and surface as "Load failed" in the app.
_SSE_COMMENT = ": keep-alive\n\n"


def _sse(event: dict) -> str:
    compact = {k: v for k, v in event.items() if v is not None}
    return f"data: {json.dumps(compact, ensure_ascii=False)}\n\n"


def _task_sse_event(kind: str, task) -> dict:
    """Same payload the persistent WebSocket uses — one shape, both transports."""
    return ws_hub.task_event(kind, task)


def _persist_stream_trace(exchange_id: int | None, session: activity.ActivitySession) -> None:
    if not exchange_id:
        return
    try:
        update_exchange_trace(exchange_id, session.trace_payload())
    except Exception:
        pass


def _ask_stream_chunks(payload: AskRequest) -> Iterator[str]:
    """The streamed turn itself: admission checks now, then a generator of SSE
    text. Shared by ``/ask/stream`` (sent as the HTTP response) and
    ``/ask/start`` (sent over the socket), so both carry the same events.

    Same brain as ``/ask``, but streams live activity as SSE.

    Event shapes (one JSON object per ``data:`` line):
        {"type":"activity","text":"→ thinking ...", "task_id":"t1"?}
            — status / task banners; ``task_id`` present for background workers
        {"type":"task","task_id":"t1","status":"done","title":"...","result":"..."}
            — structured background-task lifecycle (started/done/failed/…)
            so the app can update the chat bubble with the real result
        {"type":"answer","answer":"...","spoken":"..."?,"display":"..."?,
         "screen_context_signal":"..."?,"screen_context_candidates":[...]?}
            — final reply (once). `answer` is the full text. `spoken` and
              `display` are present only when the request set voice=true and
              the second pass produced them (one call producing both — see
              spoken.spoken_and_display). Text callers get neither key.
              `screen_context_signal`/`screen_context_candidates` are present
              only when the request carried a `screen_context` card — see
              orchestrator/screen_context.py + docs/screen-context-brain.md.
        {"type":"error","error":"..."}                — agent failure
        {"type":"done"}                               — stream is finished

    Auth / rate-limit / lockout are identical to ``/ask``. The plain ``/ask``
    endpoint is unchanged for the phone UI and any non-streaming clients.
    """
    # Each stream registers its OWN task-event listener (removed when the
    # stream ends). It used to replace the process-wide sink and restore the
    # one it found on exit, so two overlapping users' streams dropped each
    # other's events: whichever ended first put back a sink that no longer
    # included the other stream.
    listener_handle: int | None = None
    # This handler's own body runs in the context the scoping middleware set
    # (verified — see _user_scope_middleware's docstring), but the plain
    # `threading.Thread` spawned below as `_run` does NOT inherit it, so the
    # value has to be captured here and re-bound explicitly inside that
    # thread, mirroring the existing `activity.bind_current(session)` pattern
    # a few lines below for the identical reason.
    caller_user_id = user_scope.current_user_id()
    from . import origin_device as _origin_device

    caller_origin_device = _origin_device.current()
    scrub_for_caller = public_surface.should_scrub(caller_user_id)
    _check_conversation_not_foreign(payload.conversation_id)
    _apply_edit(payload)
    # Production admission (rate / in-flight / quota) — raised here so it
    # becomes a real HTTP 429 before the SSE response starts. The ticket is
    # released by whichever ends first: the worker thread or the generator.
    ask_ticket = ask_limits.admit()

    def generate() -> Iterator[str]:
        nonlocal listener_handle
        _ask_enter()
        try:
            with activity.session() as session:
                session.user_id = caller_user_id
                session.conversation_id = payload.conversation_id
                try:
                    session.preexisting_task_ids = {
                        t.id for t in task_runner.registry().all()
                    }
                except Exception:
                    session.preexisting_task_ids = set()

                def _sink(kind: str, task, detail: str = "") -> None:
                    # A monitor / scheduled run is NOT this conversation's work
                    # — never let it into this stream. It is surfaced by GET
                    # /monitors instead.
                    if task_runner.task_is_monitor(task):
                        return
                    # Another user's task is none of this stream's business;
                    # that user's own stream has its own listener.
                    if not _task_belongs_to(task, caller_user_id):
                        return
                    # Nor is a task another conversation started: its updates
                    # belong in that conversation, not in whichever chat
                    # happens to be streaming when they arrive.
                    if not _task_for_stream(task, session):
                        return
                    # A task an earlier message started stays that message's:
                    # this reply only carries work it started itself. Taking
                    # it here put its result under both messages (and in both
                    # saved traces), so the chat showed it more than once.
                    if task.id in (session.preexisting_task_ids or set()):
                        return
                    # Nor one a LATER message's turn dispatched while this
                    # stream was still open.
                    if activity.claimed_by_other(task.id, session):
                        return
                    # Same banners the local terminal shows; print_task_event
                    # also mirrors into this session via activity.publish_line.
                    session.note_task(task.id)
                    ev = _task_sse_event(kind, task)
                    if scrub_for_caller:
                        ev = public_surface.scrub_task_event(ev)
                    session.put(ev)
                    if kind != "tool_failed":
                        ui.print_task_event(kind, task, stream=sys.stderr)

                listener_handle = task_runner.add_event_listener(_sink)

                result: dict = {}
                exchange_id: int | None = None
                screen_outcome_holder: dict = {}

                def _forward(event: dict) -> str | None:
                    kind = event.get("type")
                    if kind == "activity":
                        # A helper an EARLIER message started reports to that
                        # message, not to this turn (same rule as its task events).
                        if event.get("task_id") and (
                            event["task_id"] in (session.preexisting_task_ids or set())
                            or activity.claimed_by_other(event["task_id"], session)
                        ):
                            return None
                        session.record_activity(event)
                        from . import now_line

                        said = now_line.plain(event.get("text"))
                        if said:
                            event = {**event, "plain": public_surface.guard_text(said) if scrub_for_caller else said}
                        if scrub_for_caller:
                            # Someone other than the owner: no model names,
                            # internal tool names, paths or raw output.
                            text = public_surface.scrub_line(event.get("text"))
                            if not text and not said:
                                return None
                            event = {**event, "text": text}
                        return _sse(event)
                    if kind == "task":
                        session.record_task(event)
                        _persist_stream_trace(exchange_id, session)
                        return _sse(event)
                    if kind in ("input_request", "input_resolved"):
                        if scrub_for_caller:
                            event = public_surface.scrub_input_event(event)
                        return _sse(event)
                    if kind in ("reply_start", "reply_delta", "diagram", "preparing", "task_update"):
                        # The reply as it is being written (a preview; the
                        # "answer" event that follows is the reply itself).
                        return _sse(event)
                    return None

                reply_preview = public_surface.ReplyPreview(scrub_for_caller)

                def _on_text(event: dict) -> None:
                    for out in reply_preview.feed(event):
                        session.put(out)

                def _run() -> None:
                    # Status lines from core.run are attributed via this
                    # thread id — rebind off the generator thread that created
                    # the session onto the thread that actually runs the agent.
                    session.thread_id = threading.get_ident()
                    # Bind the ContextVar HERE (this thread owns it for the
                    # whole run) so start_task on a later tool-pool thread
                    # still notes t1 onto this stream. Must not be bound in
                    # the SSE generator — that is resumed across anyio
                    # threads and cannot reset a ContextVar token.
                    _token = activity.bind_current(session)
                    _user_token = user_scope.set_current_user_id(caller_user_id)
                    _origin_device.set_current(caller_origin_device)
                    try:
                        query, screen_outcome_holder["outcome"] = _augmented_query_and_screen_outcome(payload)
                        snip_answer = getattr(screen_outcome_holder["outcome"], "answer", None)
                        if snip_answer is not None:
                            result["answer"] = snip_answer
                        else:
                            # Interjections: the user may add to this turn while it runs
                            # (POST /ask/inject); the loop reads them before each step.
                            inbox_token = turn_inbox.open(payload.conversation_id, caller_user_id)
                            from . import client_surface
                            surface_token = client_surface.set_current(payload.client)
                            _note_timezone(payload.tz)
                            try:
                                result["answer"] = core_run(
                                    query,
                                    manager=True,
                                    voice=payload.voice,
                                    source="api",
                                    exclude_tools=headless_excluded_tools() | (getattr(screen_outcome_holder["outcome"], "exclude_tools", None) or set()),
                                    conversation_id=payload.conversation_id,
                                    thought_source=(lambda: _take_interjections(inbox_token, result)) if inbox_token else None,
                                    # Spoken turns are heard, not read: nothing to show early.
                                    on_text=None if payload.voice else _on_text,
                                )
                            finally:
                                client_surface.reset(surface_token)
                                result["unconsumed"] = turn_inbox.close(inbox_token)
                    except Exception as exc:
                        print(f"[server] /ask/stream failed: {exc}", file=sys.stderr, flush=True)
                        from . import user_errors

                        # Computed here, where the caller's identity is bound.
                        result["error"] = user_errors.for_caller(exc)
                        result["error_meta"] = user_errors.meta_for_caller(exc)
                    finally:
                        # Decrement here (inside the worker), NOT in the SSE
                        # generator — the generator is abandoned when the
                        # client disconnects (iOS suspend), but this finally
                        # always runs when core_run finishes.
                        pending_turns.end(pending_id)
                        inflight.end(payload.conversation_id)
                        ask_ticket.release()
                        activity.reset_current(_token)
                        user_scope.reset_current_user_id(_user_token)
                        # Unblock the generator if it's waiting on the queue
                        # with nothing left to drain from core_run itself.
                        session.put({"type": "_run_finished"})

                # Track in-flight BEFORE starting the worker so a reconnecting
                # client that polls /messages immediately sees processing=true.
                # Paired with inflight.end in _run's finally (survives SSE cancel).
                inflight.begin(payload.conversation_id)
                # Durable "sent, not yet answered" marker (pending_turns.py):
                # if the process dies mid-turn the question is still there.
                pending_turns.clear_stale(payload.conversation_id)
                user_input.supersede(payload.conversation_id)
                pending_id = pending_turns.begin(payload.conversation_id, payload.text)
                try:
                    worker = threading.Thread(target=_run, name="ask-stream", daemon=True)
                    worker.start()
                except Exception:
                    pending_turns.end(pending_id)
                    inflight.end(payload.conversation_id)
                    raise

                run_finished = False
                while True:
                    try:
                        event = session.q.get(timeout=1.0)
                    except queue.Empty:
                        if run_finished and _stream_tasks_done(session):
                            break
                        if not worker.is_alive() and run_finished:
                            break
                        yield _SSE_COMMENT
                        continue

                    if event is None:
                        break
                    if event.get("type") == "_run_finished":
                        run_finished = True
                        if payload.conversation_id:
                            exchange_id = latest_user_exchange_id(payload.conversation_id)
                            _persist_user_attachments(exchange_id, payload)
                            if exchange_id and result.get("interjections"):
                                try:
                                    from .logging_store import merge_exchange_trace

                                    merge_exchange_trace(exchange_id, {"interjections": result["interjections"]})
                                except Exception:
                                    pass
                        if "error" in result:
                            yield _sse({"type": "error", "error": result["error"], **result.get("error_meta", {})})
                            _persist_stream_trace(exchange_id, session)
                            break
                        # A send_file call this turn is already merged onto the
                        # exchange's trace by core.run() itself (foreground case;
                        # a dispatched background task's files surface on
                        # conversation reload instead) — surface it here too so
                        # the app doesn't need to reload to see it.
                        answer_files = get_exchange_trace(exchange_id).get("attachments") or []
                        answer_text = result.get("answer", "")
                        if scrub_for_caller:
                            answer_text = public_surface.scrub_answer(answer_text, asked=payload.text)
                        # Computed once, before the event is emitted, so a
                        # voice turn has exactly one speech decision. `spoken`
                        # and `display` are None (and then dropped by _sse)
                        # when this is not a voice request or the second pass
                        # produced nothing. `answer` is the agent text,
                        # unchanged.
                        spoken, display = _spoken_and_display_for_voice(payload, answer_text)
                        screen_outcome = screen_outcome_holder.get("outcome")
                        yield _sse({
                            "type": "answer",
                            "answer": answer_text,
                            "attachments": answer_files or None,
                            "spoken": spoken,
                            "display": display,
                            "screen_context_signal": screen_outcome.signal if screen_outcome else None,
                            "screen_context_candidates": screen_outcome.candidates if screen_outcome else None,
                            "screen_snip_ms": getattr(screen_outcome, "ms", None),
                            # Interjections posted too late for this run to read: the client
                            # sends them as the next turn so nothing the user said is lost.
                            "unconsumed": result.get("unconsumed") or None,
                        })
                        _persist_stream_trace(exchange_id, session)
                        # Keep streaming activity from tasks this request
                        # spawned. Drain the queue FIRST — a fast worker can
                        # finish (and queue its tool lines + done event)
                        # before we even enter this tail; checking
                        # _stream_tasks_done first would drop those lines.
                        tail_deadline = time.monotonic() + _STREAM_TAIL_SECONDS
                        while time.monotonic() < tail_deadline:
                            try:
                                event = session.q.get(timeout=1.0)
                            except queue.Empty:
                                if _stream_tasks_done(session):
                                    break
                                yield _SSE_COMMENT
                                continue
                            if event is None:
                                break
                            forwarded = _forward(event)
                            if forwarded:
                                yield forwarded
                        # Last non-blocking drain for anything that arrived
                        # between the Empty and the done check.
                        while True:
                            try:
                                event = session.q.get_nowait()
                            except queue.Empty:
                                break
                            if event is None:
                                break
                            forwarded = _forward(event)
                            if forwarded:
                                yield forwarded
                        break

                    forwarded = _forward(event)
                    if forwarded:
                        yield forwarded

                _persist_stream_trace(exchange_id, session)
                yield _sse({"type": "done"})
                worker.join(timeout=5)
        finally:
            if listener_handle is not None:
                task_runner.remove_event_listener(listener_handle)
                listener_handle = None
            _ask_leave()
            ask_ticket.release()

    return generate()


@app.post("/ask/stream", dependencies=[Depends(_require_auth)])
def ask_stream(payload: AskRequest) -> StreamingResponse:
    """The streamed turn as one HTTP response (see ``_ask_stream_chunks``)."""
    return StreamingResponse(
        _ask_stream_chunks(payload),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",  # disable nginx/caddy response buffering
        },
    )


class AskStartRequest(AskRequest):
    # Chosen by the client BEFORE it sends, so events that reach its socket
    # ahead of this request's own response are already recognised.
    turn_id: str


@app.post("/ask/start", dependencies=[Depends(_require_auth)])
def ask_start(payload: AskStartRequest) -> dict:
    """Start a turn whose events arrive on the caller's ``/ws`` socket as
    ``{"type":"turn","turn_id",...,"seq":n,"event":{...}}`` (the same events
    ``/ask/stream`` sends). A dropped socket can ask for what it missed with
    ``{"type":"turn_resume","turn_id":...,"after":n}``. Refusals (rate limit,
    quota, a conversation that is not the caller's) are ordinary HTTP errors
    here, before anything starts."""
    from . import turn_stream

    if not turn_stream.valid_id(payload.turn_id):
        raise HTTPException(status_code=400, detail="turn_id must be 8-64 letters, digits, - or _")
    # Claim the id first: only then are the limits counted and the turn built,
    # so a repeated request can never hold a place it will not use.
    if not turn_stream.reserve(payload.turn_id, user_scope.current_user_id(), payload.conversation_id):
        raise HTTPException(status_code=409, detail="that turn has already started")
    try:
        chunks = _ask_stream_chunks(payload)
    except BaseException:
        turn_stream.release(payload.turn_id)
        raise
    turn_stream.run(payload.turn_id, chunks)
    return {"started": True, "turn_id": payload.turn_id, "conversation_id": payload.conversation_id}


def _task_belongs_to(task, user_id) -> bool:
    """Whether `task` is `user_id`'s (owner semantics: an unbound caller and
    the owner id both mean the owner, who also owns legacy NULL-stamped tasks).

    The stream's task adoption used to be keyed on "appeared after this stream
    opened", and the process-global event sink fans EVERY task event to the
    newest stream — so on a shared server user A's stream swallowed user B's
    task (title, result, the worker's tool lines). Both paths now require
    ownership."""
    owner = user_scope.OWNER_USER_ID
    task_uid = getattr(task, "user_id", None)
    if user_id is None or user_id == owner:
        return task_uid is None or task_uid == owner
    return task_uid is not None and task_uid == user_id


def _task_for_stream(task, session) -> bool:
    """Whether a task's updates belong on this /ask/stream.

    A task started from a chat records its conversation. When both the task
    and the stream name a conversation they must match: a background worker
    that conversation 1 started must never report into conversation 2's
    stream just because conversation 2's reply was open at the time (it used
    to, and the desktop app then filed the result under conversation 2). A
    task with no conversation is only this stream's when this request is the
    one that noted it. A stream with no conversation (an older client) keeps
    the old behaviour.
    """
    stream_conv = getattr(session, "conversation_id", None)
    if not stream_conv:
        return True
    task_conv = getattr(task, "conversation_id", None)
    if task_conv:
        return task_conv == stream_conv
    return getattr(task, "id", None) in (session.task_ids or set())


def _stream_tasks_done(session: activity.ActivitySession) -> bool:
    """Keep the SSE tail open while any task THIS request spawned is live.

    Discovers newly-created tasks even if ``note_task`` missed them (the
    start_task-on-a-pool-thread case) by treating anything that appeared in
    the registry after this stream opened as belonging to it. Tasks that
    were already running when the user sent this message are left alone —
    their own originating stream is responsible for them.
    """
    try:
        preexisting = session.preexisting_task_ids or set()
        for task in task_runner.registry().all():
            # A monitor / scheduled run is never this request's work — never
            # adopt it (that would both leak its events into the stream and
            # hold the stream open waiting for it).
            if task_runner.task_is_monitor(task):
                continue
            if not _task_belongs_to(task, getattr(session, "user_id", None)):
                continue
            if not _task_for_stream(task, session):
                continue
            if task.id not in preexisting and not activity.claimed_by_other(task.id, session):
                session.note_task(task.id)
    except Exception:
        pass
    if not session.task_ids:
        return True
    for task_id in list(session.task_ids):
        task = task_runner.registry().get(task_id)
        if task is not None and task_runner.task_is_monitor(task):
            continue
        if task is not None and not task.is_terminal():
            return False
    return True


@app.post("/webhook/github")
async def github_webhook(request: Request) -> dict:
    """GitHub push webhook. HMAC-verified; no bearer token required.

    Responds immediately — git pull runs detached and only when idle.
    """
    secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="server misconfigured: GITHUB_WEBHOOK_SECRET is not set",
        )
    body = await request.body()
    sig = request.headers.get("x-hub-signature-256", "")
    if not verify_signature(body, sig, secret):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid signature",
        )
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid JSON body",
        ) from exc
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid JSON body",
        )
    result = deploy_queue.on_push(payload)
    return {"ok": True, "result": result}


@app.post("/webhook/release")
async def release_webhook() -> dict:
    """The desktop release workflow calls this when every system's build is
    published, so the "new version" mail goes out now instead of at the next
    15-minute poll. No token and no body: it only asks for a feed check, and
    the check announces nothing but what the published feed says, once."""
    from . import release_notices

    return {"ok": True, "checking": release_notices.nudge()}


@app.get("/webhook/whatsapp")
async def whatsapp_webhook_verify(request: Request) -> PlainTextResponse:
    """Meta WhatsApp Cloud API webhook verification handshake.

    Meta GETs with ``hub.mode``, ``hub.verify_token``, ``hub.challenge``. We
    echo the challenge as plain text when the token matches; otherwise 403.
    No bearer auth — Meta cannot present one.
    """
    if not whatsapp_cloud.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="server misconfigured: WhatsApp Cloud API env vars are not set",
        )
    params = request.query_params
    echoed = whatsapp_cloud.verify_challenge(
        params.get("hub.mode"),
        params.get("hub.verify_token"),
        params.get("hub.challenge"),
    )
    if echoed is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="verification failed",
        )
    return PlainTextResponse(content=echoed)


def _wa_production() -> bool:
    from . import deployment

    return deployment.is_production()


@app.post("/webhook/whatsapp")
async def whatsapp_webhook(request: Request) -> dict:
    """Meta WhatsApp Cloud API inbound webhook. No bearer token.

    When ``WHATSAPP_APP_SECRET`` is set, ``X-Hub-Signature-256`` is verified
    (same HMAC scheme as GitHub). Always returns ``{"ok": true}`` for a
    parseable-or-not body so a malformed payload cannot 500 into a Meta
    retry storm; allowlisted auto-replies run in a background thread.
    """
    if not whatsapp_cloud.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="server misconfigured: WhatsApp Cloud API env vars are not set",
        )
    body = await request.body()
    app_secret = os.environ.get("WHATSAPP_APP_SECRET", "").strip()
    if not app_secret and _wa_production():
        # Without the secret anyone could post fake messages. Refuse.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="server misconfigured: WHATSAPP_APP_SECRET is not set",
        )
    if app_secret:
        sig = request.headers.get("x-hub-signature-256", "")
        if not verify_signature(body, sig, app_secret):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid signature",
            )
    try:
        payload = json.loads(body) if body else {}
        if not isinstance(payload, dict):
            payload = {}
        whatsapp_cloud.handle_webhook(payload)
    except Exception as exc:  # noqa: BLE001 — never 500 into Meta retries
        print(f"[server] /webhook/whatsapp handler error: {exc}", file=sys.stderr, flush=True)
    return {"ok": True}


@app.get("/tasks", dependencies=[Depends(_require_auth)])
def list_tasks(include_monitors: bool = False, sources: str | None = None) -> dict:
    """Background tasks the caller can see.

    By DEFAULT this excludes monitor / scheduled runs (source_kind 'schedule'
    or 'watcher') — those are not part of any conversation; they are surfaced
    by GET /monitors instead. A caller that wants them can
    opt in with `?include_monitors=true`, or name the sources explicitly with
    `?sources=schedule,watcher` (an allow-list that wins over include_monitors)."""
    wanted = {part.strip() for part in sources.split(",") if part.strip()} if sources else None
    scrub = public_surface.should_scrub()
    return {"tasks": [
        public_surface.scrub_task_summary(t.summary()) if scrub else t.summary()
        for t in task_runner.tasks_for_caller(include_monitors=include_monitors, sources=wanted)
    ]}


@app.get("/tasks/{task_id}", dependencies=[Depends(_require_auth)])
def get_task(task_id: str) -> dict:
    task = task_runner.get_task_for_caller(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"no task '{task_id}'")
    summary = task.summary()
    return public_surface.scrub_task_summary(summary) if public_surface.should_scrub() else summary


@app.post("/tasks/{task_id}/cancel", dependencies=[Depends(_require_auth)])
def cancel_task(task_id: str) -> dict:
    task = task_runner.get_task_for_caller(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"no task '{task_id}'")
    if task.is_terminal():
        return {"cancelled": False, "status": task.status.value, "detail": "already finished"}
    task_runner.request_cancel(task)
    return {"cancelled": True, "status": TaskStatus.CANCELLED.value}


class ThoughtRequest(BaseModel):
    text: str = Field(default="", description="A note, direction or question for the running task.")


@app.post("/tasks/{task_id}/thought", dependencies=[Depends(_require_auth)])
def post_task_thought(task_id: str, payload: ThoughtRequest) -> dict:
    """Drop a thought into a background task's inbox — the HTTP twin of the
    manager-only ``send_thought`` tool. The worker reads it before its next
    step and acknowledges it in its live progress (a ``task_log`` line on
    ``/ws``). A thought posted to an already-finished task is kept as
    undelivered rather than dropped, mirroring the tool."""
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    # Ownership first — another user's task must 404 exactly like a miss,
    # never reveal that the id exists via a successful post_thought.
    if task_runner.get_task_for_caller(task_id) is None:
        raise HTTPException(status_code=404, detail=f"no task '{task_id}'")
    res = task_runner.registry().post_thought(task_id, text)
    if not res.get("found"):
        raise HTTPException(status_code=404, detail=f"no task '{task_id}'")
    return {"queued": True, "task_id": task_id, "terminal": bool(res.get("terminal"))}


@app.get("/suggestions", dependencies=[Depends(_require_auth)])
def get_suggestions(wait: bool = False) -> dict:
    """Personal suggestion cards for the new-chat screen (suggestions.py).
    Returns at once: cached cards, or plain defaults while personal ones are
    worked out in the background (pass wait=true to block for them)."""
    from . import suggestions

    return suggestions.for_current_user(wait=wait)


@app.get("/connectors/agents", dependencies=[Depends(_require_auth)])
def list_agent_permissions() -> dict:
    """Coding agents (Cursor, Claude Code) and whether the person allowed aanya to use them."""
    from . import agent_permissions

    return {"agents": agent_permissions.listing()}


@app.post("/connectors/agents/{agent}/{action}", dependencies=[Depends(_require_auth)])
def set_agent_permission(agent: str, action: str) -> dict:
    from . import agent_permissions

    if agent not in agent_permissions.AGENTS or action not in ("allow", "revoke"):
        raise HTTPException(status_code=404, detail="unknown agent or action")
    ok = agent_permissions.grant(agent) if action == "allow" else agent_permissions.revoke(agent)
    if action == "allow" and not ok:
        raise HTTPException(status_code=503, detail="couldn't save that right now")
    return {"agents": agent_permissions.listing()}


# ---------------------------------------------------------------- questions
#
# Cards aanya puts in the chat when she needs the person (tools/ask_user.py,
# user_input.py): choices, approvals, or a box to type into.


class InputAnswer(BaseModel):
    selected: list[str] = []
    text: str = ""


@app.get("/inputs", dependencies=[Depends(_require_auth)])
def list_inputs(conversation_id: str | None = None) -> dict:
    """The caller's open questions — one conversation, or all of them (the
    sidebar's "needs you" marks)."""
    rows = user_input.pending(conversation_id)
    return {"inputs": [_public_input(r) for r in rows]}


@app.post("/inputs/{request_id}/answer", dependencies=[Depends(_require_auth)])
def answer_input(request_id: str, payload: InputAnswer) -> dict:
    try:
        return user_input.answer(request_id, payload.selected, payload.text)
    except LookupError:
        raise HTTPException(status_code=404, detail="no such question")
    except ValueError as exc:
        raise HTTPException(status_code=409 if "already" in str(exc) else 400, detail=str(exc))


@app.post("/inputs/{request_id}/dismiss", dependencies=[Depends(_require_auth)])
def dismiss_input(request_id: str) -> dict:
    if not user_input.dismiss(request_id):
        raise HTTPException(status_code=404, detail="no such open question")
    return {"ok": True}


def _public_input(row: dict) -> dict:
    card = user_input.public_row(row)
    try:
        if public_surface.should_scrub(user_scope.current_user_id()):
            card = public_surface.scrub_input_event({"input": card})["input"]
    except Exception:
        pass
    return card


# ---------------------------------------------------------------- monitors
#
# "Monitors" is what Harsh calls the WATCHERS system (orchestrator/watchers/):
# a separate always-on daemon holds a live connection to an external source
# (Gmail IMAP IDLE, a DOM observer in the automation browser, a polling
# page-diff) and, every time one fires, logs an event and dispatches a
# background task to handle it. GET shows that. POST starts, stops, and
# removes a watcher, and enable/disable/cancel a scheduled job — a different
# mechanism, a different id space, so the paths stay distinct
# (`/monitors/scheduled/...` is registered before any `/monitors/{id}` route).
#
# Reads go to the DURABLE STORE directly rather than proxying the daemon
# (orchestrator/watchers/daemon.py). The daemon is a loopback HTTP app whose
# watcher routes would just re-serve these same Postgres rows, so going to
# the store is one fewer process that has to be up: monitors still list
# (with their full event history) while the daemon is stopped. The store
# already degrades to empty on an unreachable DB — the `degraded`/`note`
# fields below are how a client tells "nothing configured" apart from
# "couldn't read it", and how it learns the daemon isn't running (a stored
# `status` is the last state the daemon wrote, so it can read 'running' while
# nothing is actually watching).
#
# Mutations of a WATCHER go through the daemon on purpose. The live thread
# lives only in that process (`manager().start` / `stop` / `remove`); calling
# `manager()` here would start a second copy inside the server. The daemon's
# HTTP routes are those methods. A scheduled monitor has no live thread —
# `enabled` on the schedules row is the whole switch, and `cancel` deletes it.

_MONITORS_DEFAULT_EVENTS = 50
_MONITORS_MAX_EVENTS = 200


def _iso_or_none(value) -> str | None:
    """Timestamps come back from psycopg as datetimes; a value that came out
    of an event payload can already be a string. Accept both, never guess."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _collapse(text, limit: int = 300) -> str:
    """One whitespace-collapsed line, capped — event payloads carry email
    subjects/snippets that can contain newlines and be arbitrarily long."""
    return " ".join(str(text or "").split())[:limit]


def _monitor_event_summary(payload: dict) -> str:
    """A short human line for one run, from whatever the source actually put
    in the payload. Each source in orchestrator/watchers/sources/ carries
    different fields (web_page: snippet,
    browser_dom: text) — this picks the most informative one that is really
    there instead of assuming a single schema, and returns "" if none is."""
    sender = _collapse(payload.get("from"), 120)
    subject = _collapse(payload.get("subject"), 160)
    if sender and subject:
        return f"{sender}: {subject}"
    if subject:
        return subject
    if sender:
        return sender
    for key in ("snippet", "text", "message", "summary", "title", "url"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return _collapse(value)
    return ""


def _monitor_event_title(payload: dict, fallback: str) -> str:
    """A one-line title for one run. Source-specific so a Gmail monitor reads
    as the mail it found rather than as a generic event."""
    source = str(payload.get("source") or "").strip()
    subject = _collapse(payload.get("subject"), 160)
    url = _collapse(payload.get("url"), 200)
    if source == "web_page":
        return f"Page changed: {url}" if url else "Page changed"
    if source == "browser_dom":
        return f"New item on {url}" if url else "New item"
    return subject or source or fallback


def _monitor_event_found(payload: dict) -> bool:
    """Did this run surface something NEW?

    A watcher_events row only ever exists because a source called emit(), and
    every source emits ONLY on a real change — web_page when the page's text hash moved, browser_dom on a matching DOM
    mutation. manager._on_event logs the event and dispatches the task in the
    same breath, and nothing anywhere logs a "nothing happened" row, so for
    the payloads this system actually writes TODAY the honest answer is
    always True, and that is the documented best-effort default below.

    This is not invented data, it is the store's own semantics read back: an
    event in the table IS a run that found something. If a future source ever
    writes a negative case it can say so explicitly — an explicit boolean
    (found/new/changed) or a count/list wins over the default, so this keeps
    working if the signal ever becomes explicit rather than implied.
    """
    for key in ("found", "new", "changed", "has_new", "is_new"):
        value = payload.get(key)
        if isinstance(value, bool):
            return value
    for key in ("new_count", "count", "new_items"):
        value = payload.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return value > 0
        if isinstance(value, list):
            return len(value) > 0
    return True


def _watchers_allowed() -> bool:
    """Whether the caller may see or control watchers ("monitors").

    Watchers live in ONE loopback daemon that runs as the server owner (their
    credentials, their identity) and whose store has no per-user scoping, so
    on a shared production server every watcher route is the owner's alone.
    Anyone else could otherwise list the owner's watchers and event payloads
    (email subjects, page diffs) and start/stop/remove them. Dev mode and the
    owner are unchanged. Scheduled monitors are per-user and stay open."""
    from . import deployment

    return (not deployment.is_production()) or user_scope.is_owner(user_scope.effective_user_id())


def _admin_in_production(resolved: auth_store.ResolvedUser = Depends(_resolved_user)) -> None:
    """Platform-wide settings: in production only an admin may touch them."""
    from . import deployment

    if deployment.is_production() and not resolved.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin required")


def _apply_edit(payload) -> None:
    """An edited message starts a new version from the turn before it, so the
    model and the chat never see the old message or what followed it."""
    edit_of = getattr(payload, "edit_of", None)
    if not edit_of or not payload.conversation_id or str(payload.conversation_id).startswith("day:"):
        return
    from . import conversations

    if not conversations.rewind_for_edit(payload.conversation_id, int(edit_of)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="message not found")


def _check_conversation_not_foreign(conversation_id: str | None) -> None:
    """404 when `conversation_id` is another user's thread.

    /ask replays the thread into the model's context and logs the new turn
    into it, and that replay reads the exchange log by id alone — so naming
    someone else's conversation id read (and wrote) their history. An id that
    does not exist at all is still allowed through (the thread is simply
    empty), so no existing client flow changes."""
    if not conversation_id or str(conversation_id).startswith("day:"):
        return
    from . import conversations

    if conversations.get_conversation(conversation_id) is None and conversations.exists_unscoped(conversation_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="conversation not found")


def _watcher_daemon_alive() -> bool:
    """Whether the watcher daemon is listening on loopback (default port
    8791; overridable via AANYA_WATCHER_PORT, the same variable the daemon
    binds with). Used only to EXPLAIN the status field, never to read data —
    and it can't do the reading anyway, since the store is the source of
    truth. Never raises: a refused connection on loopback returns instantly,
    and the timeout caps a hung daemon well under a second so it can never
    turn a monitors read into a stall."""
    import socket

    host = "127.0.0.1"
    try:
        port = int(os.environ.get("AANYA_WATCHER_PORT", "8791"))
    except ValueError:
        port = 8791
    try:
        with socket.create_connection((host, port), timeout=0.5) as sock:
            sock.settimeout(0.5)
            sock.sendall(b"GET /health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
            return b"200" in sock.recv(64)
    except Exception:
        return False


def _monitor_view(row: dict, event_count: int, latest_payload: dict | None) -> dict:
    """One monitor in the shape the desktop app consumes. `last_summary` is
    the same human line as its newest event's `summary`, so the list and the
    detail view can never disagree about what a monitor last found."""
    return {
        "id": int(row["id"]),
        "name": row.get("name") or "",
        "type": row.get("type") or "",
        "status": row.get("status") or "",
        "created_at": _iso_or_none(row.get("created_at")),
        "last_event_at": _iso_or_none(row.get("last_event_at")),
        "last_error": row.get("last_error") or None,
        "event_count": int(event_count),
        "last_summary": _monitor_event_summary(latest_payload or {}) or None,
    }


def _monitors_note(*, store_ok: bool, error: str | None, daemon_alive: bool) -> str | None:
    """The explanatory field: None when everything is healthy, otherwise why
    the answer may be empty or stale. A dead store wins over a dead daemon —
    it is the more serious of the two."""
    if not store_ok:
        return (
            "watcher store unreachable, so monitors could not be read: "
            f"{error or 'unknown error'}"
        )
    if not daemon_alive:
        port = os.environ.get("AANYA_WATCHER_PORT", "8791")
        return (
            f"watcher daemon is not reachable on 127.0.0.1:{port} — 'status' is the last "
            "state it recorded and nothing is being watched until it is running again"
        )
    return None


def _public_note(note: str | None) -> str | None:
    """A monitors `note` as the caller should see it: the owner (and dev mode)
    keep the technical detail (store errors, the daemon's port); a non-owner
    on a production server gets one plain sentence, with the detail logged."""
    if not note:
        return note
    from . import user_errors

    return user_errors.for_caller(note, user_errors.MONITORS_UNAVAILABLE, where="monitors")


def _scheduled_view(row: dict, run_count: int, latest_run: dict | None) -> dict:
    """One SCHEDULED monitor (a job in orchestrator/schedules/store.py) in the
    shape the desktop app renders in the Monitors tab. Mirrors _monitor_view's
    keys where they exist (name/status/last_summary) and adds the
    schedule-specific ones (kind/cadence/next_run_at/run_count)."""
    return {
        "id": int(row["id"]),
        "kind": "schedule",
        "name": row.get("title") or "",
        "type": row.get("kind") or "",
        "cadence": row.get("cadence") or "",
        "status": "enabled" if row.get("enabled") else "disabled",
        "created_at": _iso_or_none(row.get("created_at")),
        "next_run_at": _iso_or_none(row.get("next_run_at")),
        "last_run_at": _iso_or_none(row.get("last_run_at")),
        "run_count": int(run_count),
        "last_summary": (latest_run or {}).get("summary") or None,
    }


def _scheduled_note(*, store_ok: bool, error: str | None) -> str | None:
    """The scheduled-side counterpart of _monitors_note. None when healthy."""
    if not store_ok:
        return (
            "schedule store unreachable, so scheduled monitors could not be read: "
            f"{error or 'unknown error'}"
        )
    return None


@app.get("/monitors/runs", dependencies=[Depends(_require_auth)])
def monitor_runs() -> dict:
    """Monitor runs happening now, plus ones that finished in the last 15
    minutes: what each was asked to do, its live steps, and its result. The
    desktop pins these above the conversations as view-only threads."""
    now = time.time()
    scrub = public_surface.should_scrub()
    runs = []
    for t in task_runner.tasks_for_caller(sources={"schedule", "watcher"}):
        ended = getattr(t, "finished_at", None)
        if t.is_terminal() and (not ended or now - ended > 15 * 60):
            continue
        row = t.summary()
        # What the monitor was asked, without the machinery appended to it
        # (the pre-check's fetched output, the repeated-work note).
        row["request"] = re.split(r"\n\s*\n(?:Precheck result|\[Repeated work\])", t.request or "")[0].strip()
        row["created_at"] = getattr(t, "created_at", None)
        row["started_at"] = getattr(t, "started_at", None)
        row["finished_at"] = ended
        # Which monitor this run belongs to: every run of one schedule (or one
        # watcher) carries the same title, so the app shows them as one thread.
        row["monitor_key"] = f"{t.source_kind}:{t.title}"
        if scrub:
            row = public_surface.scrub_task_summary(row)
            row["request"] = public_surface.scrub_answer(row.get("request") or "")
        runs.append(row)
    runs.sort(key=lambda r: (r["status"] in ("done", "failed", "cancelled"), -(r.get("created_at") or 0)))
    return {"runs": runs}


def _monitor_request_text(text: str) -> str:
    """What a monitor was asked, without what the runner appends to it."""
    return re.split(r"\n\s*\n(?:Precheck result|\[Repeated work\])", text or "")[0].strip()


@app.get("/monitors/thread", dependencies=[Depends(_require_auth)])
def monitor_thread(key: str, limit: int = 30) -> dict:
    """Earlier runs of ONE monitor, oldest first, so the app can show all of a
    monitor's runs as one conversation. `key` is a run's `monitor_key` from
    GET /monitors/runs ("schedule:<title>" or "watcher:<title>")."""
    from .tasks import store as task_store

    kind, _, title = (key or "").partition(":")
    if kind not in ("schedule", "watcher") or not title:
        raise HTTPException(status_code=400, detail="key must be schedule:<title> or watcher:<title>")
    scrub = public_surface.should_scrub()
    runs = []
    for r in reversed(task_store.monitor_runs(kind, title, limit=limit)):
        def _ts(v):
            return v.timestamp() if hasattr(v, "timestamp") else v
        row = {
            "id": r.get("local_id"),
            "key": r.get("id"),
            "title": r.get("title"),
            "status": r.get("status"),
            "result": r.get("result"),
            "error": r.get("error"),
            "request": _monitor_request_text(r.get("request") or ""),
            "created_at": _ts(r.get("created_at")),
            "started_at": _ts(r.get("started_at")),
            "finished_at": _ts(r.get("finished_at")),
            "source_kind": kind,
        }
        if scrub:
            row["result"] = public_surface.scrub_answer(row.get("result") or "") or row.get("result")
            row["request"] = public_surface.scrub_answer(row.get("request") or "")
        runs.append(row)
    return {"key": key, "runs": runs}


@app.get("/monitors", dependencies=[Depends(_require_auth)])
def list_monitors() -> dict:
    """aanya's monitors: what each one is and how much it has found.

    Covers BOTH halves of the monitors system — `monitors` is the watchers
    (orchestrator/watchers/: browser_dom / web_page) and
    `scheduled` is the scheduled jobs (orchestrator/schedules/). Harsh's
    "Ishita email monitor" exists as one of EACH, and they are exposed as
    two separate entries: different mechanism, id, cadence and coverage, so
    fusing them would hide which one actually fired.

    Read-only, bearer-auth'd and user-scoped exactly like GET /tasks, and never
    a 500 — an unreachable store or a stopped daemon come back as an
    empty/complete list plus `degraded`/`note`."""
    snapshot = (
        watcher_store.monitors_snapshot()
        if _watchers_allowed()
        else {"ok": True, "watchers": [], "event_counts": {}, "latest_events": {}}
    )
    sched = schedule_store.schedules_snapshot()
    watchers_visible = _watchers_allowed()
    # The watcher daemon is the owner's (see _watchers_allowed); whether it is
    # up is none of a non-owner's business and must not raise a note for them.
    # Only worth a note when there is something that should be watching: an
    # empty list with no daemon is the normal idle state, not a problem.
    should_watch = any((r.get("status") or "") == "running" for r in snapshot["watchers"])
    daemon_alive = _watcher_daemon_alive() if watchers_visible and should_watch else True
    monitors = [
        _monitor_view(
            row,
            snapshot["event_counts"].get(int(row["id"]), 0),
            snapshot["latest_events"].get(int(row["id"])),
        )
        for row in snapshot["watchers"]
    ]
    scheduled = [
        _scheduled_view(
            row,
            sched["run_counts"].get(int(row["id"]), 0),
            sched["latest_runs"].get(int(row["id"])),
        )
        for row in sched["schedules"]
    ]
    notes = [
        note
        for note in (
            _monitors_note(
                store_ok=snapshot["ok"], error=snapshot.get("error"), daemon_alive=daemon_alive
            ),
            _scheduled_note(store_ok=sched["ok"], error=sched.get("error")),
        )
        if note
    ]
    return {
        "monitors": monitors,
        "scheduled": scheduled,
        "degraded": (not snapshot["ok"]) or (not sched["ok"]),
        "daemon": daemon_alive,
        "note": _public_note(" | ".join(notes) or None),
    }


@app.get("/monitors/scheduled/{schedule_id}", dependencies=[Depends(_require_auth)])
def get_scheduled_monitor(schedule_id: int, limit: int = _MONITORS_DEFAULT_EVENTS) -> dict:
    """One SCHEDULED monitor plus its newest runs, newest first (`?limit=`
    overrides the default 50, hard-capped at 200). Each run carries when it
    ran, its outcome status, whether it produced something (`found`, derived —
    see schedules/store.py) and a short summary. An unknown id is a clean 404;
    an unreachable store is a 200 carrying an explanatory `note`, never a 500."""
    limit = max(1, min(int(limit), _MONITORS_MAX_EVENTS))
    detail = schedule_store.schedule_detail(schedule_id, limit=limit)
    if not detail["ok"]:
        return {
            "monitor": None,
            "runs": [],
            "run_count": 0,
            "degraded": True,
            "note": _public_note(_scheduled_note(store_ok=False, error=detail.get("error"))),
        }
    if not detail["found"]:
        raise HTTPException(status_code=404, detail=f"no scheduled monitor '{schedule_id}'")

    runs = [
        {
            "id": int(r["id"]),
            "at": _iso_or_none(r.get("at")),
            "kind": "schedule",
            "title": r.get("summary") or detail["schedule"]["title"],
            "summary": r.get("summary") or "",
            "found": r.get("found"),
            "status": r.get("status"),
            "task_id": None,
            "task_status": r.get("status"),
        }
        for r in detail["runs"]
    ]
    latest = runs[0] if runs else None
    monitor = _scheduled_view(
        detail["schedule"],
        detail["run_count"],
        {"summary": latest["summary"]} if latest else None,
    )
    return {
        "monitor": monitor,
        "runs": runs,
        "run_count": detail["run_count"],
        "degraded": False,
        "note": _scheduled_note(store_ok=True, error=None),
    }


@app.get("/monitors/{monitor_id}", dependencies=[Depends(_require_auth)])
def get_monitor(monitor_id: int, limit: int = _MONITORS_DEFAULT_EVENTS) -> dict:
    """One monitor plus its newest runs, newest first (`?limit=` overrides the
    default 50, hard-capped at 200). An unknown id is a clean 404; an
    unreachable store is still a 200 carrying an explanatory `note`, never a
    500 and never a traceback."""
    limit = max(1, min(int(limit), _MONITORS_MAX_EVENTS))
    if not _watchers_allowed():
        raise HTTPException(status_code=404, detail=f"no monitor '{monitor_id}'")
    detail = watcher_store.monitor_detail(monitor_id, limit=limit)
    if not detail["ok"]:
        return {
            "monitor": None,
            "events": [],
            "event_count": 0,
            "degraded": True,
            "daemon": _watcher_daemon_alive(),
            "note": _public_note(_monitors_note(store_ok=False, error=detail.get("error"), daemon_alive=True)),
        }
    if not detail["found"]:
        raise HTTPException(status_code=404, detail=f"no monitor '{monitor_id}'")

    daemon_alive = _watcher_daemon_alive()
    monitor = _monitor_view(
        detail["watcher"],
        detail["event_count"],
        detail["events"][0]["payload"] if detail["events"] else None,
    )
    events = []
    for ev in detail["events"]:
        payload = ev.get("payload") or {}
        events.append(
            {
                "id": int(ev["id"]),
                "at": _iso_or_none(ev.get("created_at")),
                "kind": str(payload.get("source") or detail["watcher"].get("type") or "event"),
                "title": _monitor_event_title(payload, monitor["name"]),
                "summary": _monitor_event_summary(payload),
                "found": _monitor_event_found(payload),
                # The payload the daemon writes today (see manager._on_event
                # and the sources) records no task id — it logs the event and
                # dispatches the task as two separate steps — so these stay
                # null rather than being guessed from a title/timestamp match.
                "task_id": None,
                "task_status": None,
            }
        )
    return {
        "monitor": monitor,
        "events": events,
        "degraded": False,
        "daemon": daemon_alive,
        "note": _public_note(_monitors_note(store_ok=True, error=None, daemon_alive=daemon_alive)),
    }


def _watcher_state(monitor_id: int) -> dict:
    """The GET-shaped watcher monitor, or a degraded body. Raises 404 when
    the store is up and the id is not in it."""
    if not _watchers_allowed():
        raise HTTPException(status_code=404, detail=f"no monitor '{monitor_id}'")
    detail = watcher_store.monitor_detail(monitor_id)
    if not detail["ok"]:
        return {
            "ok": False,
            "monitor": None,
            "degraded": True,
            "note": _public_note(_monitors_note(
                store_ok=False,
                error=detail.get("error"),
                daemon_alive=_watcher_daemon_alive(),
            )),
        }
    if not detail["found"]:
        raise HTTPException(status_code=404, detail=f"no monitor '{monitor_id}'")
    latest = detail["events"][0]["payload"] if detail["events"] else None
    return {
        "ok": True,
        "monitor": _monitor_view(detail["watcher"], detail["event_count"], latest),
    }


def _mutate_watcher(monitor_id: int, method: str, path: str) -> dict:
    """Start or stop one watcher via the daemon (manager().start/stop), then
    re-read the store so `monitor` is the same object GET already returns."""
    current = _watcher_state(monitor_id)
    if not current["ok"]:
        return current
    from .tools.watchers import call_daemon

    result = call_daemon(method, path)
    if result.get("error"):
        if result.get("status") == 404:
            raise HTTPException(status_code=404, detail=str(result["error"]))
        return {
            "ok": False,
            "monitor": current["monitor"],
            "degraded": True,
            "note": _public_note(str(result["error"])),
        }
    refreshed = _watcher_state(monitor_id)
    message = result.get("message")
    if message and refreshed.get("ok"):
        refreshed["message"] = message
    return refreshed


def _scheduled_state(schedule_id: int) -> dict:
    """The GET-shaped scheduled monitor, or a degraded body. Raises 404 when
    the store is up and the id is not in it."""
    detail = schedule_store.schedule_detail(schedule_id)
    if not detail["ok"]:
        return {
            "ok": False,
            "monitor": None,
            "degraded": True,
            "note": _public_note(_scheduled_note(store_ok=False, error=detail.get("error"))),
        }
    if not detail["found"]:
        raise HTTPException(status_code=404, detail=f"no scheduled monitor '{schedule_id}'")
    latest = detail["runs"][0] if detail["runs"] else None
    return {
        "ok": True,
        "monitor": _scheduled_view(
            detail["schedule"],
            detail["run_count"],
            {"summary": latest.get("summary")} if latest else None,
        ),
    }


def _set_scheduled_enabled(schedule_id: int, enabled: bool) -> dict:
    current = _scheduled_state(schedule_id)
    if not current["ok"]:
        return current
    updated = schedule_store.set_enabled(schedule_id, enabled)
    if updated is None:
        return {
            "ok": False,
            "monitor": current["monitor"],
            "degraded": True,
            "note": _public_note(_scheduled_note(store_ok=False, error="could not update the schedule")),
        }
    if not updated:
        raise HTTPException(status_code=404, detail=f"no scheduled monitor '{schedule_id}'")
    return _scheduled_state(schedule_id)


@app.post("/monitors/scheduled/{schedule_id}/enable", dependencies=[Depends(_require_auth)])
def enable_scheduled_monitor(schedule_id: int) -> dict:
    return _set_scheduled_enabled(schedule_id, True)


@app.post("/monitors/scheduled/{schedule_id}/disable", dependencies=[Depends(_require_auth)])
def disable_scheduled_monitor(schedule_id: int) -> dict:
    return _set_scheduled_enabled(schedule_id, False)


@app.post("/monitors/scheduled/{schedule_id}/cancel", dependencies=[Depends(_require_auth)])
def cancel_scheduled_monitor(schedule_id: int) -> dict:
    """Delete a scheduled monitor. Same store call as the schedule_task tool's
    cancel — the row is gone, not merely disabled."""
    current = _scheduled_state(schedule_id)
    if not current["ok"]:
        return current
    deleted = schedule_store.cancel(schedule_id)
    if deleted:
        return {"ok": True}
    snap = schedule_store.schedules_snapshot()
    if not snap["ok"]:
        return {
            "ok": False,
            "degraded": True,
            "note": _public_note(_scheduled_note(store_ok=False, error=snap.get("error"))),
        }
    still = any(int(row["id"]) == schedule_id for row in snap["schedules"])
    if still:
        return {
            "ok": False,
            "monitor": current["monitor"],
            "degraded": True,
            "note": "could not cancel the scheduled monitor",
        }
    return {"ok": True}


class CreateMonitorRequest(BaseModel):
    prompt: str = ""
    attachments: list[AttachmentMeta] = Field(default_factory=list)


# The worker decides manage_watchers vs schedule_task from this text plus the
# system prompt. It is not a parser — the user's words are passed through
# unchanged underneath, attachments included via the same augment_query /ask uses.
_CREATE_MONITOR_PREAMBLE = (
    "Set up the monitor described below. Use your existing tools: "
    "manage_watchers when it should fire the moment something happens, "
    "or schedule_task when it should run on a clock. Do not edit the database "
    "by hand. When it exists, report its id and whether it is a watcher or a schedule. "
    "If it cannot be set up, end with ONE plain sentence saying why, written for "
    "someone who is not technical (the desktop app shows it to them as-is).\n\n"
    "The user's request:\n"
)

# For a caller who may not use watchers (a non-owner on a production server:
# manage_watchers is OWNER_ONLY and hidden from their worker), the preamble
# must not send the worker after a tool it does not have — that run ends with
# no monitor and nothing to show for it. A frequent schedule with a precheck is
# the closest thing to "right away" they can have.
_CREATE_MONITOR_PREAMBLE_SCHEDULES_ONLY = (
    "Set up the monitor described below with schedule_task — instant watchers "
    "are not available to this user, so do not try manage_watchers. For anything "
    "meant to fire 'the moment' something happens, use a frequent interval (every "
    "5-10 minutes) with a precheck so it only acts when something new appears. "
    "Do not edit the database by hand. When it exists, report its id. If it cannot "
    "be set up, end with ONE plain sentence saying why, written for someone who is "
    "not technical (the desktop app shows it to them as-is).\n\n"
    "The user's request:\n"
)


def _create_monitor_preamble() -> str:
    return _CREATE_MONITOR_PREAMBLE if _watchers_allowed() else _CREATE_MONITOR_PREAMBLE_SCHEDULES_ONLY


@app.post("/monitors/create", dependencies=[Depends(_require_auth)])
def create_monitor(payload: CreateMonitorRequest) -> dict:
    """Hand a plain-English monitor request to a background worker.

    The worker is a normal agent run (the same ``runner.dispatch`` path /ask's
    manager uses for heavy work) with manage_watchers and schedule_task, so
    aanya's own tooling decides which kind to create. The response is the
    task id the desktop already polls via GET /tasks/{id}. source_kind stays
    ``task`` — a create is not itself a watcher or schedule run, and those
    stay hidden from the conversation task list.
    """
    from .attachments import augment_query

    prompt = augment_query(payload.prompt, [a.model_dump() for a in payload.attachments])
    if not prompt.strip():
        raise HTTPException(status_code=400, detail="prompt or attachments required")
    title_src = " ".join((payload.prompt or "Create a monitor").split())
    title = title_src if len(title_src) <= 80 else title_src[:77] + "..."
    task = task_runner.dispatch(
        title=title,
        request=_create_monitor_preamble() + prompt,
        voice=False,
        source_kind="task",
    )
    return {
        "ok": True,
        "task_id": task.id,
        "status": task.status.value,
        "task": task.summary(),
    }


@app.post("/monitors/{monitor_id}/start", dependencies=[Depends(_require_auth)])
def start_monitor(monitor_id: int) -> dict:
    """Resume a watcher. Already-running is success, with the daemon's own
    "already running" message attached — not an error."""
    return _mutate_watcher(monitor_id, "POST", f"/watchers/{monitor_id}/start")


@app.post("/monitors/{monitor_id}/stop", dependencies=[Depends(_require_auth)])
def stop_monitor(monitor_id: int) -> dict:
    """Pause a watcher. Its config stays; start resumes it."""
    return _mutate_watcher(monitor_id, "POST", f"/watchers/{monitor_id}/stop")


@app.post("/monitors/{monitor_id}/remove", dependencies=[Depends(_require_auth)])
def remove_monitor(monitor_id: int) -> dict:
    """Delete a watcher (manager().remove). Unknown id is 404."""
    current = _watcher_state(monitor_id)
    if not current["ok"]:
        return current
    from .tools.watchers import call_daemon

    result = call_daemon("DELETE", f"/watchers/{monitor_id}")
    if result.get("error"):
        if result.get("status") == 404:
            raise HTTPException(status_code=404, detail=str(result["error"]))
        return {
            "ok": False,
            "monitor": current["monitor"],
            "degraded": True,
            "note": _public_note(str(result["error"])),
        }
    return {"ok": True}


def _ws_snapshot_for_caller(*, is_admin: bool = False) -> dict:
    """Handshake snapshot filtered to the effective caller's tasks.

    ``ws_hub.snapshot_with_backfill`` is process-wide (every live task +
    log line); apply the same visibility rule as GET /tasks so a non-owner
    app never paints another user's workers on connect. Owner scope
    unchanged (NULL + OWNER_USER_ID).
    """
    # Same ownership predicate GET /tasks uses, so the two can never disagree
    # (monitors are excluded inside the snapshot by default).
    frames = ws_hub.snapshot_with_backfill(visible=task_runner.task_visible_to_caller)
    snap = frames[0] if frames else {
        "type": "snapshot",
        "tasks": [],
        "activity_backfill": [],
        "aanya_busy": False,
    }
    visible_ids = {t.id for t in task_runner.tasks_for_caller()}
    snap["tasks"] = [
        {**t, "mine": True} for t in (snap.get("tasks") or [])
        if str(t.get("id") or t.get("task_id") or "") in visible_ids
    ]
    # task_log lines are admin-only on /ws (see ws_hub._ADMIN_ONLY_EVENTS);
    # the backfill must match what the connection would receive live.
    snap["activity_backfill"] = [
        e for e in (snap.get("activity_backfill") or [])
        if is_admin and str(e.get("task_id") or "") in visible_ids
    ]
    if not is_admin and public_surface.should_scrub():
        snap["tasks"] = [public_surface.scrub_task_summary(t) for t in snap["tasks"]]
    return snap


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """Persistent live feed for the app: activity lines, task lifecycle,
    and per-task log entries, without polling GET /tasks.

    Auth is the same bearer token as every other endpoint. Browsers pass it
    as ``?token=``; other clients may send ``Authorization: Bearer``. After
    a successful handshake the server sends ``hello`` then a ``snapshot`` of
    current tasks, then streams events until the client disconnects.
    """
    ip = _client_ip(websocket)
    try:
        resolved = _resolve_token(ip, _ws_token(websocket))
    except HTTPException as exc:
        # Accept-then-close so the client (and TestClient) gets a real
        # WebSocket close with an error payload, not a failed HTTP upgrade.
        await websocket.accept()
        try:
            await websocket.send_json({"type": "error", "error": str(exc.detail)})
        except Exception:
            pass
        close_code = 4401
        if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
            close_code = 4408
        elif exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            close_code = 4503
        await websocket.close(code=close_code)
        return

    # /ws bypasses the HTTP middleware that binds user_scope, so set it
    # here — otherwise the snapshot filter would always see the unbound
    # (owner) default and leak every user's tasks to every connection.
    _user_token = user_scope.set_current_user_id(resolved.user_id)
    await websocket.accept()
    conn = ws_hub.connect(websocket, user_id=resolved.user_id, is_admin=bool(resolved.is_admin))
    try:
        conn.put({"type": "hello"})
        # Snapshot includes task summaries + recent-log backfill so a
        # reconnecting client can paint Live/Tasks immediately — scoped
        # to this connection's caller.
        conn.put(_ws_snapshot_for_caller(is_admin=bool(resolved.is_admin)))
        await ws_hub.serve(conn)
    finally:
        ws_hub.disconnect(conn)
        user_scope.reset_current_user_id(_user_token)


@app.websocket("/device/ws")
async def device_link_endpoint(websocket: WebSocket) -> None:
    """App-native outbound device link — the desktop Mac dials OUT.

    Auth mirrors ``/ws`` exactly (Bearer header preferred, else ``?token=``;
    accept-then-close with 4401/4408/4503 on failure). After a successful
    ``hello`` frame the device is registered under THIS user's id only
    (``transport="ws"``) and tool calls are pushed down the socket via
    ``device_link.hub``. See ``docs/device_link.md`` for the frame protocol.
    """
    ip = _client_ip(websocket)
    supplied = _ws_token(websocket)
    # A machine running aanya's agent connects with its own device key
    # (device_enroll.py), which opens this link and nothing else. Everything
    # else is a signed-in app, exactly as before.
    from . import device_enroll

    enrollment: dict | None = None
    if device_enroll.is_device_token(supplied):
        from starlette.concurrency import run_in_threadpool

        enrollment = await run_in_threadpool(device_enroll.resolve, supplied)
        if enrollment is None:
            await websocket.accept()
            try:
                await websocket.send_json({"type": "error", "error": "this machine's key was revoked or is not recognised"})
            except Exception:
                pass
            await websocket.close(code=4401)
            return
        uid = str(enrollment["owner"])
    else:
        try:
            resolved = _resolve_token(ip, supplied)
        except HTTPException as exc:
            await websocket.accept()
            try:
                await websocket.send_json({"type": "error", "error": str(exc.detail)})
            except Exception:
                pass
            close_code = 4401
            if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
                close_code = 4408
            elif exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
                close_code = 4503
            await websocket.close(code=close_code)
            return
        uid = str(resolved.user_id)

    await websocket.accept()
    link: device_link.DeviceLink | None = None
    device_id = ""
    try:
        # First frame must be hello with a non-empty device_id.
        try:
            raw = await websocket.receive_json()
        except WebSocketDisconnect:
            return
        except Exception:
            try:
                await websocket.send_json(
                    {"type": "error", "error": "expected a hello JSON frame"}
                )
                await websocket.close(code=1003)
            except Exception:
                pass
            return

        if not isinstance(raw, dict) or (raw.get("type") or "").strip() != "hello":
            try:
                await websocket.send_json(
                    {"type": "error", "error": "first frame must be type=hello"}
                )
                await websocket.close(code=1003)
            except Exception:
                pass
            return

        device_id = str(raw.get("device_id") or "").strip()
        if not device_id:
            try:
                await websocket.send_json(
                    {"type": "error", "error": "hello.device_id is required"}
                )
                await websocket.close(code=1003)
            except Exception:
                pass
            return

        name = str(raw.get("name") or "").strip() or device_id
        kind = "computer"
        if enrollment is not None:
            # The server decides an agent's identity; the hello cannot claim
            # another device's id or name. A copy restored from a snapshot
            # (same key, different machine) connects as its own device.
            device_id = str(enrollment["device_id"])
            name = str(enrollment["name"])
            kind = "server"
            host_id = str(raw.get("host_id") or "").strip()
            saved = await run_in_threadpool(device_enroll.resolve, supplied, host_id=host_id)
            if saved and saved.get("restored"):
                suffix = "".join(c for c in host_id if c.isalnum())[-8:] or "copy"
                device_id = f"{device_id}-{suffix}"
                name = f"{name}-restored"
        platform = str(raw.get("platform") or "").strip()
        caps_raw = raw.get("capabilities") or []
        if not isinstance(caps_raw, list):
            caps_raw = []
        capabilities = tuple(
            str(c).strip() for c in caps_raw if str(c).strip()
        )
        app_version = str(raw.get("version") or "").strip()
        os_version = str(raw.get("os") or raw.get("os_version") or "").strip()
        arch = str(raw.get("arch") or "").strip()

        try:
            device_registry.register(
                uid,
                device_id,
                0,
                name,
                platform=platform,
                transport="ws",
                capabilities=capabilities,
                kind=kind,
                version=app_version,
                os_version=os_version,
                arch=arch,
            )
        except ValueError as exc:
            try:
                await websocket.send_json({"type": "error", "error": str(exc)})
                await websocket.close(code=1003)
            except Exception:
                pass
            return

        # Remember what connected (app version, OS) so the admin panel can
        # show it after the device has gone offline too. Best-effort.
        try:
            from . import device_history

            device_history.note(
                uid, device_id, name=name, platform=platform,
                version=app_version, os_version=os_version, arch=arch,
            )
        except Exception:
            pass

        loop = asyncio.get_running_loop()
        link = device_link.DeviceLink(uid, device_id, websocket, loop)
        device_link.hub.register(uid, device_id, link)
        # hello itself counts as the first liveness touch.
        link.touch()
        try:
            await websocket.send_json(
                {"type": "hello_ack", "device_id": device_id}
            )
        except Exception:
            return
        await link.serve()
    finally:
        # Only tear down what THIS socket owns. A reconnecting Mac opens its
        # new socket (and re-registers) before this old one finishes closing;
        # unregistering by (user, device) alone would drop the fresh link and
        # its registry entry. When no link was ever registered here (a bad
        # hello), the registry entry — if any — belongs to another socket.
        if device_id and link is not None:
            if device_link.hub.unregister(uid, device_id, link):
                device_registry.unregister(uid, device_id)
            try:
                from . import device_history

                device_history.touch(uid, device_id)
            except Exception:
                pass


@app.get("/schedules", dependencies=[Depends(_require_auth)])
def list_schedules() -> dict:
    return {"schedules": schedule_store.all_schedules()}


@app.get("/settings/coding-concurrency", dependencies=[Depends(_require_auth), Depends(_admin_in_production)])
def get_coding_concurrency() -> dict:
    """How many Cursor / Claude Code agents may run at once, plus live counts."""
    return coding_concurrency.get_status()


@app.post("/settings/coding-concurrency", dependencies=[Depends(_require_auth), Depends(_admin_in_production)])
def set_coding_concurrency(payload: CodingConcurrencyRequest) -> dict:
    coding_concurrency.set_limit(payload.limit)
    return coding_concurrency.get_status()


class DeviceRegisterRequest(BaseModel):
    device_id: str = Field(..., min_length=1)
    bridge_port: int = Field(..., ge=1, le=65535)
    name: str = ""
    # Per-device secret the client generated; the server stores it and sends
    # it back as the Bearer token when calling the bridge. NEVER echoed in
    # any response payload (see _device_payload). Cap length so a buggy
    # client can't stuff megabytes into the in-memory registry.
    bridge_secret: str = Field(default="", max_length=512)
    platform: str = Field(default="", max_length=64)


class DeviceHeartbeatRequest(BaseModel):
    device_id: str = Field(..., min_length=1)
    bridge_port: int | None = Field(default=None, ge=1, le=65535)
    name: str | None = None
    bridge_secret: str | None = Field(default=None, max_length=512)
    platform: str | None = Field(default=None, max_length=64)


def _device_payload(info) -> dict:
    """Public device view. bridge_secret must NEVER leave the server — it is
    the credential the server uses to call the device's local bridge, and
    leaking it (even to the device's own owner via /device/list) would let
    any holder of a session token impersonate the server to that bridge."""
    caps = list(getattr(info, "capabilities", ()) or ())
    return {
        "device_id": info.device_id,
        "bridge_port": info.bridge_port,
        "name": info.name,
        "user_id": info.user_id,
        "platform": info.platform,
        "transport": getattr(info, "transport", "ssh") or "ssh",
        "capabilities": caps,
        "registered_at": info.registered_at,
        "last_seen": info.last_seen,
    }


def _port_conflict_messages(uid: str | None = None) -> list[str]:
    """Human-readable strings for /device/list's conflicts key.

    With `uid`, only conflicts that involve one of THAT user's devices, and
    never any detail about whose the others are: the unscoped version told
    every caller which bridge ports other users' devices held."""
    out: list[str] = []
    for port, devices in device_registry.port_conflicts():
        if uid is not None and not any(d.user_id == uid for d in devices):
            continue
        n = len(devices)
        out.append(
            f"bridge port {port} is claimed by {n} live devices — commands "
            "will reach only the one whose tunnel actually holds the port"
        )
    return out


@app.post("/device/register")
def device_register(
    payload: DeviceRegisterRequest,
    resolved: auth_store.ResolvedUser = Depends(_resolved_user),
) -> dict:
    """Thin client announces itself — upserts into the CALLER's device pool.

    Auth is ``_resolved_user`` (not bare ``_require_auth``) on purpose: the
    earlier version resolved the caller and then threw the identity away, so
    every device landed in one global pool and any authenticated user could
    have run shell commands on another user's Mac. Same class of bug that
    was found for /sync, /schedules and /conversations — fail closed, scope
    every device to ``str(resolved.user_id)``.
    """
    uid = str(resolved.user_id)
    try:
        info = device_registry.register(
            uid,
            payload.device_id,
            payload.bridge_port,
            payload.name or "",
            bridge_secret=payload.bridge_secret or "",
            platform=payload.platform or "",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Warn when ANOTHER live device (different device_id — this user's or
    # anyone else's) is already registered on the same bridge_port. Only one
    # reverse-SSH tunnel can actually hold a given server-side port, so
    # commands aimed at this newly-registered device will miss until it
    # reconnects on a free port.
    warning: str | None = None
    for port, devices in device_registry.port_conflicts():
        if port != info.bridge_port:
            continue
        others = [d for d in devices if not (d.user_id == uid and d.device_id == info.device_id)]
        if others:
            # Name only the caller's OWN other devices; another user's device
            # is "another user's device" — never its name or id.
            names = ", ".join(
                f"{d.name} ({d.device_id})" if d.user_id == uid else "another user's device"
                for d in others
            )
            warning = (
                f"bridge port {port} is already taken by {names} — commands "
                "will not reach this device until it reconnects on a free port"
            )
            break
    body: dict = {"ok": True, "device": _device_payload(info)}
    if warning:
        body["warning"] = warning
    return body


@app.post("/device/heartbeat")
def device_heartbeat(
    payload: DeviceHeartbeatRequest,
    resolved: auth_store.ResolvedUser = Depends(_resolved_user),
) -> dict:
    """Refresh last_seen so the device stays in list_live() for THIS user."""
    uid = str(resolved.user_id)
    try:
        info = device_registry.heartbeat(
            uid,
            payload.device_id,
            bridge_port=payload.bridge_port,
            name=payload.name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if info is None:
        raise HTTPException(
            status_code=404,
            detail=f"unknown device '{payload.device_id}' — register first",
        )
    # Optional mid-life updates (platform rename, secret rotation). Mutated
    # in place under the registry's own lock? heartbeat already returned the
    # live object; a concurrent expire could race, but the window is tiny and
    # the next heartbeat re-asserts. bridge_secret is never echoed back.
    if payload.platform is not None and payload.platform.strip():
        info.platform = payload.platform.strip()
    if payload.bridge_secret is not None and payload.bridge_secret.strip():
        info.bridge_secret = payload.bridge_secret.strip()
    return {"ok": True, "device": _device_payload(info)}


@app.get("/device/list")
def device_list(
    resolved: auth_store.ResolvedUser = Depends(_resolved_user),
) -> dict:
    """ONLY the caller's live devices, plus any cross-user port conflicts."""
    uid = str(resolved.user_id)
    return {
        "devices": [_device_payload(d) for d in device_registry.list_live(uid)],
        "conflicts": _port_conflict_messages(uid),
    }


@app.post("/device/unregister")
def device_unregister(
    payload: DeviceHeartbeatRequest,
    resolved: auth_store.ResolvedUser = Depends(_resolved_user),
) -> dict:
    """Drop the CALLER's own device immediately (clean client quit).

    Returns removed=false (not an error) when the device wasn't theirs / wasn't
    registered — so a client that races an expiry doesn't get a 404, and a
    malicious caller probing another user's device_id learns nothing useful
    beyond "not removed".
    """
    uid = str(resolved.user_id)
    removed = device_registry.unregister(uid, payload.device_id)
    return {"ok": True, "removed": removed}


@app.get("/connectors", dependencies=[Depends(_require_auth)])
def connectors_list() -> dict:
    """Compat stub for desktop builds before the Composio Connectors tab: there
    are no key-based connector cards any more, so the list is always empty.
    Apps are listed by GET /connectors/apps."""
    return {"connectors": [], "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def _apps_http(exc) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.message)


@app.get("/connectors/apps", dependencies=[Depends(_require_auth)])
def connectors_apps(search: str | None = None, cursor: str | None = None, limit: int = 50,
                    kind: str | None = None) -> dict:
    """Every Composio app for the Connectors tab, the caller's own first and
    then the whole catalog by popularity, paged by ``cursor``; ``search``
    narrows it."""
    from . import composio_link

    try:
        if kind not in (None, "", "sign_in", "api_key"):
            raise HTTPException(status_code=400, detail="kind must be sign_in or api_key")
        return composio_link.list_apps(search=search, cursor=cursor, limit=limit, kind=kind or None)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — the tab must not break on an upstream hiccup
        print(f"[composio] list failed: {exc}", file=sys.stderr)
        raise HTTPException(status_code=502, detail="Couldn't load apps right now. Try again in a moment.")


@app.get("/connectors/apps/{slug}", dependencies=[Depends(_require_auth)])
def connectors_app(slug: str) -> dict:
    from . import composio_link

    try:
        return composio_link.app(slug)
    except composio_link.AppsError as exc:
        raise _apps_http(exc)
    except Exception as exc:  # noqa: BLE001
        print(f"[composio] app {slug} failed: {exc}", file=sys.stderr)
        raise HTTPException(status_code=502, detail="Couldn't check that app right now.")


async def _apps_body(request: Request) -> dict:
    """An optional JSON object body; anything else is a 400."""
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="malformed body")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="malformed body")
    for key in ("name", "account_id"):
        if body.get(key) is not None and not isinstance(body[key], str):
            raise HTTPException(status_code=400, detail="malformed body")
    return body


@app.post("/connectors/apps/{slug}/connect", dependencies=[Depends(_require_auth)])
async def connectors_app_connect(slug: str, request: Request) -> dict:
    """Start connecting one more account of this app. Body (optional):
    ``{"name": "Work"}`` for a new account under the person's own name, or
    ``{"account_id": "..."}`` to reconnect an expired or unfinished one."""
    from . import composio_link

    body = await _apps_body(request)
    try:
        return await asyncio.to_thread(composio_link.connect, slug, body.get("name"), body.get("account_id"))
    except composio_link.AppsError as exc:
        raise _apps_http(exc)


@app.post("/connectors/apps/{slug}/disconnect", dependencies=[Depends(_require_auth)])
async def connectors_app_disconnect(slug: str, request: Request) -> dict:
    """Remove one account (``{"account_id": "..."}``) or, with no body, all of them."""
    from . import composio_link

    body = await _apps_body(request)
    try:
        return await asyncio.to_thread(composio_link.disconnect, slug, body.get("account_id"))
    except composio_link.AppsError as exc:
        raise _apps_http(exc)


@app.post("/connectors/apps/{slug}/accounts/{account_id}/rename", dependencies=[Depends(_require_auth)])
async def connectors_app_rename(slug: str, account_id: str, request: Request) -> dict:
    """Give one account a new name: ``{"name": "Personal"}``."""
    from . import composio_link

    body = await _apps_body(request)
    try:
        return await asyncio.to_thread(composio_link.rename, slug, account_id, body.get("name"))
    except composio_link.AppsError as exc:
        raise _apps_http(exc)


@app.exception_handler(HTTPException)
def _http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    # Forward exc.headers: Retry-After on a 429 and WWW-Authenticate on a 401
    # are part of the response contract, and JSONResponse drops them otherwise.
    return JSONResponse(
        status_code=exc.status_code, content={"error": exc.detail}, headers=exc.headers
    )


def main() -> None:
    """Entry point for the `aanya-server` console script."""
    import threading

    import uvicorn
    from dotenv import load_dotenv

    load_dotenv()
    # Pay the cold-start costs (tool registry, embeddings client, vector
    # store) now, in the background, not on the first person's first turn.
    from . import core as _core

    threading.Thread(target=_core.warm_up, name="aanya-warm-up", daemon=True).start()
    # Which model accounts would answer right now, and an email before the main one runs dry.
    try:
        from . import provider_watch

        provider_watch.start_background()
    except Exception as exc:
        print(f"[server] provider watch did not start: {exc}", file=sys.stderr, flush=True)
    # Machines whose agent has been silent for a month lose their key.
    def _purge_agents() -> None:
        try:
            from . import device_enroll

            device_enroll.purge_stale()
        except Exception:
            pass

    threading.Thread(target=_purge_agents, name="aanya-agent-purge", daemon=True).start()

    if not _expected_token():
        print(
            "error: AANYA_API_TOKEN is not set. Generate one with:\n"
            "  python -c \"import secrets; print(secrets.token_urlsafe(32))\"\n"
            "then put it in .env as AANYA_API_TOKEN=...",
            file=sys.stderr,
        )
        raise SystemExit(1)

    # Scheduled jobs run in-process here, so this one service also gives you
    # the always-on scheduler (the main reason for putting aanya on a server).
    from .schedules import runner as schedule_runner

    schedule_runner.start_background()
    # She thinks, at irregular times, about whether anything is worth doing for
    # each person unasked (orchestrator/initiative.py). Here in main(), not the
    # app startup hook, so test clients never start it.
    try:
        from . import initiative

        initiative.start_background()
    except Exception as exc:
        print(f"[server] initiative loop did not start: {exc}", file=sys.stderr, flush=True)
    # Watchers marked running come back on their own after a reboot.
    try:
        from .watchers import keeper as watcher_keeper

        watcher_keeper.start_background()
    except Exception as exc:
        print(f"[server] watcher keeper did not start: {exc}", file=sys.stderr, flush=True)
    # Pick up the background work a previous process (a deploy, the reloader,
    # a crash) left half-done — see tasks/runner.resume_interrupted_after_restart.
    # Here in main(), not the app startup hook: test clients run that hook too.
    try:
        from .tasks import runner as _task_runner

        threading.Thread(target=_task_runner.resume_interrupted_after_restart,
                         daemon=True, name="aanya-auto-resume").start()
    except Exception as exc:
        print(f"[server] auto-resume did not start: {exc}", file=sys.stderr, flush=True)

    host = os.environ.get("AANYA_HOST", "127.0.0.1")
    port = int(os.environ.get("AANYA_PORT", "8080"))
    print(f"[server] aanya listening on {host}:{port}", file=sys.stderr, flush=True)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()

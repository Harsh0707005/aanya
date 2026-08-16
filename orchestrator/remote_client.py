"""Thin-client mode: let a local surface (CLI/`aanya-chat`/voice/TUI) send the
user's text to a REMOTE `aanya-server` (`orchestrator/server.py`) and just
render the reply, instead of running `core.run()` on this machine.

Toggled entirely by env vars (see `.env.example` / `deploy/README.md`):

    AANYA_MODE=local | server     (default: local — today's behavior, untouched)
    AANYA_SERVER_URL=https://...  (required in server mode)
    AANYA_API_TOKEN=...           (required in server mode — same token the
                                    remote server's own `_require_auth` checks;
                                    this is the client side of that same scheme)

Deliberately isolated in one module so every call site's change is a two-line
"if server mode, call `ask()` instead of `run()`" — the local path (default)
is completely untouched.

Live activity: ``ask()`` prefers ``POST /ask/stream`` (SSE) so the same status
lines the server prints locally (tool calls, task banners, nested progress)
appear on this machine in real time. The final answer is still what ``ask()``
returns — voice speaks it, the CLI boxes it, etc. Falls back to plain ``/ask``
if the server is older and has no stream endpoint.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from typing import Callable

import requests

_DEFAULT_TIMEOUT_SECONDS = 300  # core.run on the server can take a while

# ensure_device_bridge is idempotent; track that we've attempted so a failed
# start doesn't retry on every ask() (would spam stderr / respawn tunnels).
_bridge_ensure_attempted = False

ActivityCallback = Callable[[str], None]


class RemoteAskError(RuntimeError):
    """A request to the remote aanya server could not be completed."""


def is_server_mode() -> bool:
    return os.environ.get("AANYA_MODE", "local").strip().lower() == "server"


def ensure_device_bridge() -> None:
    """Start the local device bridge once, when running as a thin client.

    No-op unless AANYA_MODE=server and AANYA_BRIDGE is not disabled. Safe to
    call from ask() on every request — start() itself is idempotent. Never
    raises: a bridge failure must not block the user from talking to aanya.
    """
    global _bridge_ensure_attempted
    if not is_server_mode():
        return
    if os.environ.get("AANYA_BRIDGE", "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return
    if _bridge_ensure_attempted:
        return
    _bridge_ensure_attempted = True
    try:
        from . import device_bridge

        device_bridge.start()
    except Exception as exc:
        print(
            f"[remote_client] device bridge failed to start: {exc}",
            file=sys.stderr,
            flush=True,
        )


def _server_url() -> str:
    url = os.environ.get("AANYA_SERVER_URL", "").strip()
    if not url:
        raise RemoteAskError(
            "AANYA_MODE=server but AANYA_SERVER_URL is not set — point it at "
            "your aanya-server, e.g. https://aanya.yourdomain.com"
        )
    return url.rstrip("/")


def _token() -> str:
    token = os.environ.get("AANYA_API_TOKEN", "").strip()
    if not token:
        raise RemoteAskError(
            "AANYA_MODE=server but AANYA_API_TOKEN is not set — it must match "
            "the token configured on the remote server."
        )
    return token


def _tls_verify():
    """What to pass as requests' `verify=`.

    Real incident: `deploy/setup.sh`'s fallback path (no domain arranged) puts
    a SELF-SIGNED cert on the server, which `requests`' default verification
    correctly rejects — `SSLError(SSLCertVerificationError(... 'self-signed
    certificate' ...))`. The fix is deliberately NOT `verify=False`: that
    would accept ANY certificate from ANYONE on this connection (it carries
    AANYA_API_TOKEN and full conversation content), not just this one known
    self-signed cert — a real MITM opening, not a narrow one.

    `AANYA_SERVER_CA_CERT` lets the client PIN to that one specific
    certificate instead: `verify=<path>` makes requests trust only a
    certificate matching that exact file, so an attacker presenting a
    different certificate (even a validly-CA-signed one for a different host)
    is still rejected. Unset (the default, and the right state once the
    server has a real domain + a CA-issued cert) falls through to normal
    verification against the system trust store — nothing to configure or
    revisit when the self-signed cert is eventually replaced.
    """
    path = os.environ.get("AANYA_SERVER_CA_CERT", "").strip()
    return os.path.expanduser(path) if path else True


def _error_detail(resp: requests.Response) -> str:
    """Pull a human-readable reason out of the body without echoing secrets.

    The server's HTTPException handler returns `{"error": "..."}`; FastAPI
    validation errors use `{"detail": ...}`. Never prefer raw body when a
    structured field is present — and never include response headers (which
    could carry request echoes).
    """
    try:
        data = resp.json()
    except ValueError:
        text = (resp.text or "").strip()
        return text[:500] if text else "(empty body)"

    if not isinstance(data, dict):
        return str(data)[:500]

    for key in ("error", "detail", "message"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list) and value:
            # FastAPI 422: detail is a list of {loc, msg, type} dicts.
            parts = []
            for item in value[:5]:
                if isinstance(item, dict) and item.get("msg"):
                    parts.append(str(item["msg"]))
                else:
                    parts.append(str(item))
            if parts:
                return "; ".join(parts)
    return str(data)[:500]


def _auth_headers() -> dict:
    return {
        "Authorization": f"Bearer {_token()}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
    }


def _raise_for_http(resp: requests.Response) -> None:
    if resp.status_code == 401:
        raise RemoteAskError(
            "aanya server rejected the request: invalid or missing AANYA_API_TOKEN"
        )
    if resp.status_code == 503:
        raise RemoteAskError(
            f"aanya server unavailable: {_error_detail(resp)}"
        )
    if resp.status_code == 429:
        raise RemoteAskError(
            f"aanya server rate-limited or locked out this client: {_error_detail(resp)}"
        )
    if not resp.ok:
        raise RemoteAskError(
            f"aanya server error ({resp.status_code}): {_error_detail(resp)}"
        )


def _default_on_activity(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _parse_sse_chunk(buffer: str) -> tuple[list[dict], str]:
    """Pull complete SSE events out of a text buffer. Returns (events, rest).

    We only use the ``data:`` field (one JSON object per event). Multi-line
    data / event names / comments are ignored — the server emits the simple
    shape ``data: {...}\\n\\n``.
    """
    events: list[dict] = []
    while "\n\n" in buffer:
        raw, buffer = buffer.split("\n\n", 1)
        data_lines: list[str] = []
        for line in raw.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            # ignore event:, id:, retry:, comments
        if not data_lines:
            continue
        payload = "\n".join(data_lines).strip()
        if not payload:
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events, buffer


def _ask_via_stream(
    text: str,
    *,
    voice: bool,
    timeout: float,
    on_activity: ActivityCallback,
    conversation_id: str | None = None,
) -> str:
    """POST /ask/stream and return the answer, printing activity as it arrives.

    Returns as soon as the ``answer`` event is seen so voice can speak it
    without waiting for background-task tails. A single reader thread owns
    the response body for its whole lifetime (activity before AND after the
    answer), so a dropped connection can't leave ask() hung on a half-read
    iterator.
    """
    url = f"{_server_url()}/ask/stream"
    body: dict = {"text": text}
    if voice:
        body["voice"] = True
    if conversation_id:
        body["conversation_id"] = conversation_id

    try:
        resp = requests.post(
            url,
            json=body,
            headers=_auth_headers(),
            timeout=timeout,
            verify=_tls_verify(),
            stream=True,
        )
    except requests.exceptions.SSLError as exc:
        raise RemoteAskError(
            f"TLS certificate for {_server_url()} was not trusted: {exc}. If the server "
            "uses a self-signed certificate (deploy/setup.sh's --self-signed fallback), "
            "set AANYA_SERVER_CA_CERT to a local copy of that certificate rather than "
            "disabling verification — see deploy/README.md."
        ) from exc
    except requests.Timeout as exc:
        raise RemoteAskError(
            f"aanya server at {_server_url()} timed out after {timeout:.0f}s"
        ) from exc
    except requests.RequestException as exc:
        raise RemoteAskError(
            f"could not reach aanya server at {_server_url()}: {exc}"
        ) from exc

    # Older servers don't have /ask/stream yet — signal the caller to fall back.
    if resp.status_code == 404:
        resp.close()
        raise _StreamNotAvailable()

    try:
        _raise_for_http(resp)
    except RemoteAskError:
        resp.close()
        raise

    answer_ready = threading.Event()
    outcome: dict = {}

    def _handle(event: dict) -> None:
        etype = event.get("type")
        if etype == "activity":
            line = event.get("text")
            if isinstance(line, str) and line:
                try:
                    on_activity(line)
                except Exception:
                    pass
        elif etype == "answer":
            ans = event.get("answer")
            if isinstance(ans, str):
                outcome["answer"] = ans
            else:
                outcome["error"] = RemoteAskError(
                    "aanya server stream missing 'answer'"
                )
            answer_ready.set()
        elif etype == "error":
            err = event.get("error") or "agent error"
            outcome["error"] = RemoteAskError(f"aanya server error: {err}")
            answer_ready.set()
        elif etype == "done":
            if not answer_ready.is_set():
                outcome["error"] = RemoteAskError(
                    "aanya server stream ended without an answer"
                )
                answer_ready.set()

    def _read() -> None:
        buf = ""
        try:
            for chunk in resp.iter_content(chunk_size=1024, decode_unicode=True):
                if not chunk:
                    continue
                if isinstance(chunk, bytes):
                    chunk = chunk.decode("utf-8", errors="replace")
                buf += chunk
                events, buf = _parse_sse_chunk(buf)
                for event in events:
                    _handle(event)
            if buf.strip():
                events, _ = _parse_sse_chunk(buf + "\n\n")
                for event in events:
                    _handle(event)
        except Exception as exc:
            if not answer_ready.is_set():
                outcome["error"] = RemoteAskError(
                    f"aanya server stream interrupted: {exc}"
                )
        finally:
            try:
                resp.close()
            except Exception:
                pass
            if not answer_ready.is_set():
                outcome.setdefault(
                    "error",
                    RemoteAskError("aanya server stream ended without an answer"),
                )
            answer_ready.set()

    reader = threading.Thread(target=_read, name="aanya-stream", daemon=True)
    reader.start()

    if not answer_ready.wait(timeout=max(1.0, timeout)):
        try:
            resp.close()
        except Exception:
            pass
        raise RemoteAskError(
            f"aanya server at {_server_url()} timed out after {timeout:.0f}s"
        )

    if "error" in outcome:
        err = outcome["error"]
        if isinstance(err, RemoteAskError):
            raise err
        raise RemoteAskError(str(err))

    answer = outcome.get("answer")
    if not isinstance(answer, str):
        raise RemoteAskError("aanya server stream missing 'answer'")
    return answer


class _StreamNotAvailable(Exception):
    """Server returned 404 for /ask/stream — use plain /ask instead."""


def _ask_via_json(
    text: str,
    *,
    voice: bool,
    timeout: float,
    conversation_id: str | None = None,
) -> str:
    """POST /ask (non-streaming) — fallback for older servers / phone UI path."""
    url = f"{_server_url()}/ask"
    body: dict = {"text": text}
    if voice:
        body["voice"] = True
    if conversation_id:
        body["conversation_id"] = conversation_id

    try:
        resp = requests.post(
            url,
            json=body,
            headers=_auth_headers(),
            timeout=timeout,
            verify=_tls_verify(),
        )
    except requests.exceptions.SSLError as exc:
        raise RemoteAskError(
            f"TLS certificate for {_server_url()} was not trusted: {exc}. If the server "
            "uses a self-signed certificate (deploy/setup.sh's --self-signed fallback), "
            "set AANYA_SERVER_CA_CERT to a local copy of that certificate rather than "
            "disabling verification — see deploy/README.md."
        ) from exc
    except requests.Timeout as exc:
        raise RemoteAskError(
            f"aanya server at {_server_url()} timed out after {timeout:.0f}s"
        ) from exc
    except requests.RequestException as exc:
        raise RemoteAskError(
            f"could not reach aanya server at {_server_url()}: {exc}"
        ) from exc

    _raise_for_http(resp)

    try:
        data = resp.json()
    except ValueError as exc:
        raise RemoteAskError("aanya server returned a non-JSON response") from exc

    if not isinstance(data, dict):
        raise RemoteAskError("aanya server response was not a JSON object")

    answer = data.get("answer")
    if not isinstance(answer, str):
        raise RemoteAskError("aanya server response missing 'answer'")
    return answer


def ask(
    text: str,
    *,
    voice: bool = False,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    on_activity: ActivityCallback | None = None,
    conversation_id: str | None = None,
) -> str:
    """Send text to the remote brain and return the final answer.

    Prefers ``/ask/stream`` so live activity (tool calls, task banners, nested
    progress) is rendered on this machine as it happens — same visibility as
    local mode. ``on_activity`` defaults to printing on stderr; the TUI can
    pass its own callback. Falls back to plain ``/ask`` if the server has no
    stream endpoint (404).

    `voice=True` asks the remote brain to load the voice system-prompt
    addendum (brief spoken-style replies). Local STT/TTS still run here.

    ``conversation_id`` ties the exchange to a durable chat thread (same as
    local ``core.run``) — used to keep voice session continuity across
    ``aanya-reload`` restarts.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        raise RemoteAskError("refused: empty text — nothing to send to the server")

    # Make this device reachable from the remote brain for the lifetime of
    # this client process. No-op in local mode / when AANYA_BRIDGE=0.
    ensure_device_bridge()

    # Once per process: best-effort pull so local Postgres mirrors the remote
    # brain before we start talking through it. Never raises into ask().
    try:
        from .state_sync import note_first_ask_pull

        note_first_ask_pull()
    except Exception as exc:
        print(f"[remote_client] state sync pull skipped: {exc}", file=sys.stderr)

    callback = on_activity or _default_on_activity
    try:
        answer = _ask_via_stream(
            cleaned,
            voice=voice,
            timeout=timeout,
            on_activity=callback,
            conversation_id=conversation_id,
        )
    except _StreamNotAvailable:
        answer = _ask_via_json(
            cleaned,
            voice=voice,
            timeout=timeout,
            conversation_id=conversation_id,
        )

    # After a successful ask: best-effort push (daemon) so the server picks up
    # any local-only rows. Never blocks the answer; AANYA_SYNC=0 disables.
    try:
        from .state_sync import maybe_sync_background

        maybe_sync_background("push")
    except Exception as exc:
        print(f"[remote_client] state sync push skipped: {exc}", file=sys.stderr)

    return answer

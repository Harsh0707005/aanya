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
"""

from __future__ import annotations

import os
import sys

import requests

_DEFAULT_TIMEOUT_SECONDS = 300  # core.run on the server can take a while

# ensure_device_bridge is idempotent; track that we've attempted so a failed
# start doesn't retry on every ask() (would spam stderr / respawn tunnels).
_bridge_ensure_attempted = False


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


def ask(
    text: str,
    *,
    voice: bool = False,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
) -> str:
    """POST to the remote server's `/ask` and return `answer`.

    Matches `orchestrator/server.py`'s `AskRequest`/`AskResponse` shape.
    The server always runs with `manager=True`, so heavy work is dispatched
    to a background task THERE and this still returns promptly with an
    acknowledgement — same experience as a local manager run.

    `voice=True` asks the remote brain to load the voice system-prompt
    addendum (brief spoken-style replies). Local STT/TTS still run here.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        raise RemoteAskError("refused: empty text — nothing to send to the server")

    # Make this device reachable from the remote brain for the lifetime of
    # this client process. No-op in local mode / when AANYA_BRIDGE=0.
    ensure_device_bridge()

    url = f"{_server_url()}/ask"
    # Token is read for the header only — never interpolated into the URL,
    # log lines, or exception messages below.
    headers = {
        "Authorization": f"Bearer {_token()}",
        "Content-Type": "application/json",
    }
    body: dict = {"text": cleaned}
    if voice:
        body["voice"] = True

    try:
        resp = requests.post(url, json=body, headers=headers, timeout=timeout, verify=_tls_verify())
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
        # str(exc) is safe here: connection errors name host/port, not headers.
        raise RemoteAskError(
            f"could not reach aanya server at {_server_url()}: {exc}"
        ) from exc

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

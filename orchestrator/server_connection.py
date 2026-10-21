"""How this machine reaches a remote aanya-server: its URL, the API token, and
TLS verification. Used by state sync (`aanya-admin sync`).

    AANYA_SERVER_URL=https://aanya.yourdomain.com
    AANYA_API_TOKEN=...            # must match the token on the server
    AANYA_SERVER_CA_CERT=~/.aanya/aanya_server_ca.pem   # optional, see tls_verify()
"""

from __future__ import annotations

import os


class ServerConnectionError(RuntimeError):
    """The remote server isn't configured, or a request to it failed."""


def server_url() -> str:
    url = os.environ.get("AANYA_SERVER_URL", "").strip()
    if not url:
        raise ServerConnectionError(
            "AANYA_SERVER_URL is not set — point it at your aanya-server, "
            "e.g. https://aanya.yourdomain.com"
        )
    return url.rstrip("/")


def token() -> str:
    value = os.environ.get("AANYA_API_TOKEN", "").strip()
    if not value:
        raise ServerConnectionError(
            "AANYA_API_TOKEN is not set — it must match the token configured "
            "on the remote server."
        )
    return value


def tls_verify():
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


def auth_headers() -> dict:
    return {
        "Authorization": f"Bearer {token()}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
    }

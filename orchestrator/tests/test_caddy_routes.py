"""deploy/Caddyfile must send every FastAPI route to the backend.

A path missing from an `@api path` matcher falls through to Caddy's static
file server (main host) and comes back as an EMPTY 200 — which the desktop
app reads as success. That is how /monitors/create silently did nothing in
production. This test enumerates every route the app registers (including
the included routers) and checks both host blocks match it, using Caddy's
path-matcher glob rules.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

CADDYFILE = Path(__file__).resolve().parents[2] / "deploy" / "Caddyfile"


def _all_route_paths() -> set[str]:
    import orchestrator.server as srv

    out: set[str] = set()

    def walk(routes):
        for r in routes:
            inner = getattr(r, "router", None) if type(r).__name__ == "_IncludedRouter" else None
            if inner is not None:
                walk(inner.routes)
            elif hasattr(r, "path") and r.path not in ("", "/"):
                out.add(r.path)

    walk(srv.app.routes)
    return out


def _sites() -> dict[str, str]:
    """Top-level site blocks: {site address: body}."""
    text = CADDYFILE.read_text()
    sites: dict[str, str] = {}
    depth = 0
    name = None
    buf: list[str] = []
    for line in text.splitlines():
        stripped = line.split("#", 1)[0].rstrip()
        if depth == 0 and stripped.endswith("{"):
            name = stripped[:-1].strip()
            buf = []
        elif depth > 0:
            buf.append(line)
        depth += stripped.count("{") - stripped.count("}")
        if depth == 0 and name is not None:
            sites[name] = "\n".join(buf)
            name = None
    return sites


def _api_patterns(body: str) -> list[str]:
    m = re.search(r"@api\s+path\s+([^\n]+)", body)
    assert m, "no @api path matcher"
    return m.group(1).split()


def _caddy_path_match(pattern: str, path: str) -> bool:
    # Caddy path matcher: `*` is a wildcard; a pattern without one is exact.
    regex = "^" + ".*".join(re.escape(p) for p in pattern.split("*")) + "$"
    return re.match(regex, path) is not None


def _concrete(route: str) -> str:
    return re.sub(r"\{[^}]+\}", "x1", route)


SITES = _sites()
API_SITES = [s for s in SITES if s.startswith("aanya.") or s.startswith("api.")]


def test_both_hosts_found():
    assert any(s.startswith("api.") for s in SITES)
    assert any(s.startswith("aanya.") for s in SITES)


@pytest.mark.parametrize("site", API_SITES)
def test_every_fastapi_route_is_proxied(site):
    patterns = _api_patterns(SITES[site])
    missing = sorted(
        r for r in _all_route_paths()
        if not any(_caddy_path_match(p, _concrete(r)) for p in patterns)
    )
    assert not missing, f"{site}: routes not in @api matcher: {missing}"


@pytest.mark.parametrize("path", ["/monitors", "/monitors/create", "/monitors/7/start",
                                  "/connectors", "/connectors/google/auth/start", "/usage"])
@pytest.mark.parametrize("site", API_SITES)
def test_previously_missing_routes(site, path):
    patterns = _api_patterns(SITES[site])
    assert any(_caddy_path_match(p, path) for p in patterns)


def test_api_host_fails_loudly_for_unrouted_paths():
    body = SITES[next(s for s in SITES if s.startswith("api."))]
    # A matcher-less catch-all handle that responds 404.
    assert re.search(r"\n\thandle \{[^}]*respond[^\n]*\b404\b", body), body


def test_main_host_keeps_static_site():
    body = SITES[next(s for s in SITES if s.startswith("aanya."))]
    assert "/opt/aanya/website/out" in body
    assert "respond" not in body  # unrouted paths still go to the site

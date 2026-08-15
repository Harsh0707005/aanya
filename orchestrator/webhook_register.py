"""Idempotent GitHub webhook register/update for aanya's auto-deploy endpoint.

Call via ``aanya webhook-register`` or ``python3 scripts/register_webhook.py``.
Never prints the webhook secret — only action, hook id, owner/repo, and URL.
"""

from __future__ import annotations

import argparse
import os
import sys

import requests
from dotenv import load_dotenv


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _raise_for_status(resp: requests.Response, action: str) -> None:
    if 200 <= resp.status_code < 300:
        return
    try:
        body = resp.json()
        message = body.get("message") or resp.text
    except Exception:
        message = resp.text or "(no body)"
    raise RuntimeError(f"GitHub {action} failed ({resp.status_code}): {message}")


def _config_matches(
    existing: dict,
    *,
    url: str,
    secret: str,
    insecure_ssl: bool,
) -> bool:
    """Whether an existing hook already has the config we want.

    GitHub never returns the secret value on GET, so we treat a matching url +
    content_type + insecure_ssl + events + active as "already matching" and
    still PATCH to refresh the secret (GitHub accepts a new secret on PATCH).
    For the 'unchanged' vs 'updated' distinction we only compare visible fields;
    a PATCH that only refreshes the secret still reports 'updated' if we always
    patch — see register_webhook for the actual rule used.
    """
    cfg = existing.get("config") or {}
    want_ssl = "1" if insecure_ssl else "0"
    events = existing.get("events") or []
    return (
        cfg.get("url") == url
        and cfg.get("content_type") == "json"
        and str(cfg.get("insecure_ssl", "0")) == want_ssl
        and events == ["push"]
        and bool(existing.get("active", False))
    )


def register_webhook(
    *,
    owner: str,
    repo: str,
    url: str,
    token: str,
    secret: str,
    insecure_ssl: bool = True,
    api_url: str = "https://api.github.com",
) -> dict:
    """Create or update a push webhook pointing at ``url``. Idempotent.

    Returns ``{'action': 'created'|'updated'|'unchanged', 'hook_id': int}``.
    """
    base = api_url.rstrip("/")
    hooks_url = f"{base}/repos/{owner}/{repo}/hooks"
    headers = _headers(token)
    ssl_flag = "1" if insecure_ssl else "0"
    config = {
        "url": url,
        "content_type": "json",
        "secret": secret,
        "insecure_ssl": ssl_flag,
    }

    list_resp = requests.get(hooks_url, headers=headers, timeout=30)
    _raise_for_status(list_resp, "list hooks")
    hooks = list_resp.json()
    if not isinstance(hooks, list):
        raise RuntimeError(f"GitHub list hooks returned unexpected body: {hooks!r}")

    matching = [h for h in hooks if (h.get("config") or {}).get("url") == url]
    if matching:
        hook = matching[0]
        hook_id = hook["id"]
        already = _config_matches(hook, url=url, secret=secret, insecure_ssl=insecure_ssl)
        # Always PATCH so a rotated secret is applied even when visible fields match.
        patch_resp = requests.patch(
            f"{hooks_url}/{hook_id}",
            headers=headers,
            json={"config": config, "events": ["push"], "active": True},
            timeout=30,
        )
        _raise_for_status(patch_resp, "update hook")
        return {
            "action": "unchanged" if already else "updated",
            "hook_id": hook_id,
        }

    if hooks:
        hook = hooks[0]
        hook_id = hook["id"]
        patch_resp = requests.patch(
            f"{hooks_url}/{hook_id}",
            headers=headers,
            json={"config": config, "events": ["push"], "active": True},
            timeout=30,
        )
        _raise_for_status(patch_resp, "re-link hook")
        return {"action": "updated", "hook_id": hook_id}

    create_resp = requests.post(
        hooks_url,
        headers=headers,
        json={
            "name": "web",
            "config": config,
            "events": ["push"],
            "active": True,
        },
        timeout=30,
    )
    _raise_for_status(create_resp, "create hook")
    created = create_resp.json()
    return {"action": "created", "hook_id": created["id"]}


def main(argv: list[str] | None = None) -> None:
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Register or update the GitHub push webhook for aanya auto-deploy.",
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("AANYA_PUBLIC_URL", "").strip() or None,
        help="Public webhook URL (default: $AANYA_PUBLIC_URL). "
             "Should end with /webhook/github.",
    )
    parser.add_argument("--owner", default="Harsh0707005")
    parser.add_argument("--repo", default="aanya")
    parser.add_argument(
        "--token-env",
        default="GITHUB_DEFAULT_TOKEN",
        help="Env var holding a GitHub token with admin:repo_hook (or repo) scope.",
    )
    parser.add_argument(
        "--secret-env",
        default="GITHUB_WEBHOOK_SECRET",
        help="Env var holding the shared HMAC secret (never printed).",
    )
    parser.add_argument("--api-url", default="https://api.github.com")
    parser.add_argument(
        "--no-insecure-ssl",
        action="store_true",
        help="Tell GitHub to verify TLS (default: insecure_ssl=1 for self-signed).",
    )
    args = parser.parse_args(argv)

    secret = os.environ.get(args.secret_env, "").strip()
    if not secret:
        print(
            f"error: {args.secret_env} is not set. Generate one with:\n"
            '  python -c "import secrets; print(secrets.token_hex(32))"\n'
            f"then add it to .env as {args.secret_env}=...",
            file=sys.stderr,
        )
        sys.exit(1)

    token = os.environ.get(args.token_env, "").strip()
    if not token:
        print(
            f"error: {args.token_env} is not set. Put a GitHub token with "
            "admin:repo_hook (or repo) scope in .env.",
            file=sys.stderr,
        )
        sys.exit(1)

    url = (args.url or "").strip()
    if not url:
        print(
            "error: no webhook URL. Pass --url or set AANYA_PUBLIC_URL "
            "(e.g. https://203.0.113.10/webhook/github).",
            file=sys.stderr,
        )
        sys.exit(1)

    # Accept a bare public origin and append the path if missing.
    if not url.rstrip("/").endswith("/webhook/github"):
        url = url.rstrip("/") + "/webhook/github"

    try:
        result = register_webhook(
            owner=args.owner,
            repo=args.repo,
            url=url,
            token=token,
            secret=secret,
            insecure_ssl=not args.no_insecure_ssl,
            api_url=args.api_url,
        )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)

    action = result["action"]
    hook_id = result["hook_id"]
    print(
        f"webhook {action} for {args.owner}/{args.repo} "
        f"(hook #{hook_id}) -> {url}"
    )


if __name__ == "__main__":
    main()

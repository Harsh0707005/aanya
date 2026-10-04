"""Connectors API — one card per integration the desktop app can show.

The desktop Connectors tab needs a single place that answers "what can
aanya talk to, is it actually usable, and how do I connect it" without
the user editing ``.env`` by hand. This module owns that answer. The HTTP
routes in ``server.py`` stay a thin auth wrapper.

A connector is an integration that holds a credential, an account, an
OAuth session, or a piece of the user's own data. Plain utilities
(shell, memory, workflows, browser primitives) are not connectors. The
list below is the tools that exist in this repo, not a catalogue we
invented.

Two constraints shape every function here:

* The brain often runs on a remote box with no browser. OAuth therefore
  uses each tool's existing headless/login-url flow and asks the user to
  paste the redirect URL back. Nothing in this module opens a browser or
  reimplements OAuth.
* Credential *values* never leave this process in a response. Callers
  get env-var names, ``is_set`` flags, and account labels. A final scrub
  pass strips any secret that a tool payload accidentally included.
"""

from __future__ import annotations

import contextvars
import importlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import credentials, deployment, user_scope

# One slow upstream must not stall the tab. The UI polls this.
_PROBE_TIMEOUT_S = 8.0

_CATEGORIES = frozenset(
    {
        "Email & Calendar",
        "Workspace",
        "Code & Deploy",
        "Money",
        "AI & Models",
        "Research",
        "On this Mac",
    }
)
_AUTHS = frozenset({"oauth", "token", "local", "browser"})
_STATUSES = frozenset({"connected", "partial", "disconnected", "error", "unavailable"})

# Paste-back, not "open a browser on the server". The callback host is the
# brain's localhost, which the user's Mac cannot load — that failure is the
# signal to copy the address bar.
_PASTE_INSTRUCTIONS = (
    "Open this link in your browser, approve access, and paste the full "
    "address-bar URL back into the app. If the page fails to load on "
    "localhost, that is expected — copy the URL anyway."
)

_SECRET_NAME_MARKERS = (
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "ACCESS_KEY",
    "DATABASE_URL",
)


class ConnectorError(Exception):
    """A connector request the route should turn into an HTTP error.

    ``message`` is a plain sentence safe to show the user — never a
    credential value.
    """

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class FieldSpec:
    env: str
    label: str
    kind: str  # "secret" | "text"
    required: bool
    hint: str = ""
    placeholder: str = ""


@dataclass(frozen=True)
class Spec:
    id: str
    name: str
    blurb: str
    category: str
    auth: str
    fields: tuple[FieldSpec, ...]
    # Extra env names the credentials endpoint will accept, so a new
    # named account (OUTLOOK_ZENTRA_TENANT_ID, …) can be added without us
    # shipping a fake placeholder key. None when the names are fixed.
    env_pattern: str | None
    docs: str | None
    start_auth: bool
    complete_auth: bool
    disconnect: bool
    # Tool call used by disconnect. delink removes the cached session;
    # logout is the same idea on tools that never grew a delink action.
    disconnect_action: str | None
    tool_module: str | None
    tool_func: str | None
    probe: str


def _f(
    env: str,
    label: str,
    *,
    kind: str = "secret",
    required: bool = True,
    hint: str = "",
) -> FieldSpec:
    return FieldSpec(env=env, label=label, kind=kind, required=required, hint=hint)


_GOOGLE_FIELDS = (
    _f("GOOGLE_CLIENT_ID", "Client ID", hint="console.cloud.google.com/apis/credentials"),
    _f("GOOGLE_CLIENT_SECRET", "Client secret", hint="console.cloud.google.com/apis/credentials"),
    _f(
        "GOOGLE_REDIRECT_URI",
        "Redirect URI",
        kind="text",
        required=False,
        hint="defaults to http://localhost:8080/callback",
    ),
)


# What the Connectors tab offers: third-party SERVICES the user signs into with
# their own account or API credential (mail, calendar, notes, boards, code
# hosting, cloud). Everything else is a tool, not a connector, and stays out
# of the tab: research helpers (entity_research, web_search, image_harvester,
# instagram), things on the user's own computer (whatsapp, teams, contacts,
# meetings — no account, no API), the platform's own model keys, and Zerodha
# (a personal trading account whose tool keeps process-global state, so it
# cannot be offered to many users). Ordered as shown.
_CONNECTOR_IDS: tuple[str, ...] = (
    "google", "outlook", "notion", "trello",
    "github", "render", "godaddy", "aws", "models",
)
# Shown only to the server's owner (and in dev). The model providers' API keys
# are the PLATFORM's on a shared server — users do not connect them.
_OWNER_ONLY_CONNECTORS = frozenset({"models"})


def _catalog() -> list[Spec]:
    """The connectors a user can connect: the API integrations only."""
    by_id = {s.id: s for s in _all_specs()}
    ids = _CONNECTOR_IDS
    if _vault_mode():  # production + a non-owner caller
        ids = tuple(i for i in ids if i not in _OWNER_ONLY_CONNECTORS)
    return [by_id[i] for i in ids if i in by_id]


def _all_specs() -> list[Spec]:
    """EVERY integration spec the codebase knows, connector or not.

    The visible list (``_catalog``) is a subset. This full list stays because
    credentials.py derives the set of integration environment names to mask
    from it — hiding a tool from the Connectors tab must never un-mask its
    credentials. Order is stable so the desktop list does not jump between polls.
    """
    return [
        Spec(
            id="google",
            name="Google",
            blurb="Gmail, Calendar and Meet",
            category="Email & Calendar",
            auth="oauth",
            fields=_GOOGLE_FIELDS,
            env_pattern=None,
            docs=None,
            start_auth=True,
            complete_auth=True,
            disconnect=True,
            disconnect_action="delink_account",
            tool_module="orchestrator.tools.google_integration",
            tool_func="_google_integration",
            probe="google",
        ),
        Spec(
            id="outlook",
            name="Outlook",
            blurb="Outlook mail and calendar",
            category="Email & Calendar",
            auth="oauth",
            fields=(
                # These names are the form for a first account. A named
                # account (OUTLOOK_ZENTRA_…) is enough on its own, so they are
                # not required — otherwise a working ZENTRA setup would look partial.
                _f("OUTLOOK_DEFAULT_TENANT_ID", "Tenant ID", required=False, hint="Azure app registration"),
                _f("OUTLOOK_DEFAULT_CLIENT_ID", "Client ID", required=False, hint="Azure app registration"),
                _f(
                    "OUTLOOK_DEFAULT_CLIENT_SECRET",
                    "Client secret",
                    required=False,
                    hint="Azure app registration",
                ),
                _f(
                    "OUTLOOK_DEFAULT_REDIRECT_URI",
                    "Redirect URI",
                    kind="text",
                    required=False,
                    hint="defaults to http://localhost:8080/callback",
                ),
            ),
            env_pattern=r"^OUTLOOK_[A-Z0-9]+_(TENANT_ID|CLIENT_ID|CLIENT_SECRET|REDIRECT_URI)$",
            docs=None,
            # Link-based sign-in (start/complete_headless_login), like Google:
            # no browser is opened on the brain, the user pastes the redirect back.
            start_auth=True,
            complete_auth=True,
            disconnect=True,
            disconnect_action="logout",
            tool_module="orchestrator.tools.outlook_integration",
            tool_func="_outlook_integration",
            probe="outlook",
        ),
        Spec(
            id="notion",
            name="Notion",
            blurb="Pages and databases",
            category="Workspace",
            auth="token",
            fields=(
                _f(
                    "NOTION_DEFAULT_TOKEN",
                    "Integration token",
                    required=False,
                    hint="notion.so/my-integrations",
                ),
            ),
            env_pattern=r"^NOTION_[A-Z0-9]+_(TOKEN|CLIENT_ID|CLIENT_SECRET|REDIRECT_URI)$",
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=True,
            disconnect_action="logout",
            tool_module="orchestrator.tools.notion_integration",
            tool_func="_notion_integration",
            probe="notion",
        ),
        Spec(
            id="trello",
            name="Trello",
            blurb="Boards, lists and cards",
            category="Workspace",
            auth="token",
            fields=(
                _f("TRELLO_API_KEY", "API key", hint="trello.com/power-ups/admin"),
                _f("TRELLO_API_TOKEN", "API token", hint="trello.com/power-ups/admin"),
            ),
            env_pattern=None,
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module="orchestrator.tools.trello_integration",
            tool_func="_trello_integration",
            probe="trello",
        ),
        Spec(
            id="github",
            name="GitHub",
            blurb="Repos, issues and actions",
            category="Code & Deploy",
            auth="token",
            fields=(
                _f("GITHUB_DEFAULT_TOKEN", "Token", required=False, hint="github.com/settings/tokens"),
                _f(
                    "GITHUB_DEFAULT_API_URL",
                    "API URL",
                    kind="text",
                    required=False,
                    hint="defaults to https://api.github.com",
                ),
            ),
            env_pattern=r"^GITHUB_[A-Z0-9]+_(TOKEN|API_URL)$",
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module="orchestrator.tools.github_integration",
            tool_func="_github_integration",
            probe="github",
        ),
        Spec(
            id="render",
            name="Render",
            blurb="Services and deploys",
            category="Code & Deploy",
            auth="token",
            fields=(
                _f("RENDER_DEFAULT_API_KEY", "API key", required=False, hint="dashboard.render.com"),
            ),
            env_pattern=r"^RENDER_[A-Z0-9]+_API_KEY$",
            docs="https://api-docs.render.com/reference/list-logs",
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module="orchestrator.tools.render_integration",
            tool_func="_render_integration",
            probe="render",
        ),
        Spec(
            id="godaddy",
            name="GoDaddy",
            blurb="Domains and DNS records",
            category="Code & Deploy",
            auth="token",
            fields=(
                _f("GODADDY_API_KEY", "API key", required=False, hint="developer.godaddy.com/keys"),
                _f("GODADDY_API_SECRET", "API secret", required=False, hint="developer.godaddy.com/keys"),
            ),
            env_pattern=r"^GODADDY_[A-Z0-9]+_API_(KEY|SECRET)$",
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module="orchestrator.tools.godaddy_dns",
            tool_func="_godaddy_dns",
            probe="godaddy",
        ),
        Spec(
            id="aws",
            name="AWS",
            blurb="Accounts and cloud resources",
            category="Code & Deploy",
            auth="token",
            fields=(
                _f("AWS_ACCESS_KEY_ID", "Access key ID", required=False, hint="console.aws.amazon.com/iam"),
                _f(
                    "AWS_SECRET_ACCESS_KEY",
                    "Secret access key",
                    required=False,
                    hint="console.aws.amazon.com/iam",
                ),
                _f("AWS_SESSION_TOKEN", "Session token", required=False, hint=""),
                _f("AWS_REGION", "Region", kind="text", required=False, hint=""),
                _f("AWS_DEFAULT_REGION", "Default region", kind="text", required=False, hint=""),
                _f("AWS_PROFILE", "Profile", kind="text", required=False, hint="~/.aws/credentials"),
            ),
            env_pattern=(
                r"^AWS_[A-Z0-9]+_(ACCESS_KEY_ID|SECRET_ACCESS_KEY|SESSION_TOKEN"
                r"|REGION|ROLE_ARN|EXTERNAL_ID)$"
            ),
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module="orchestrator.tools.aws_integration",
            tool_func="_aws_integration",
            probe="aws",
        ),
        Spec(
            id="zerodha",
            name="Zerodha",
            blurb="Trading account and orders",
            category="Money",
            auth="oauth",
            fields=(
                _f("ZERODHA_AANYA_API_KEY", "API key", required=False, hint="developers.kite.trade"),
                _f("ZERODHA_AANYA_API_SECRET", "API secret", required=False, hint="developers.kite.trade"),
                _f(
                    "ZERODHA_AANYA_REDIRECT_URL",
                    "Redirect URL",
                    kind="text",
                    required=False,
                    hint="developers.kite.trade",
                ),
            ),
            env_pattern=r"^ZERODHA_[A-Z0-9]+_(API_KEY|API_SECRET|REDIRECT_URL)$",
            docs=None,
            start_auth=True,
            complete_auth=True,
            disconnect=True,
            disconnect_action="logout",
            tool_module="orchestrator.tools.zerodha_integration",
            tool_func="_zerodha_integration",
            probe="zerodha",
        ),
        Spec(
            id="entity_research",
            name="Entity research",
            blurb="Breach, web and people lookup",
            category="Research",
            auth="token",
            fields=(
                _f("SERPAPI_API_KEY", "SerpAPI key", required=False, hint="serpapi.com/manage-api-key"),
                _f("SERP_API_KEY", "SerpAPI key", required=False, hint="serpapi.com/manage-api-key"),
                _f("HIBP_API_KEY", "HIBP key", required=False, hint="haveibeenpwned.com/API/Key"),
                _f("INTELX_API_KEY", "IntelX key", required=False, hint="intelx.io"),
            ),
            env_pattern=None,
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module="orchestrator.tools.entity_research",
            tool_func="_entity_research",
            probe="entity_research",
        ),
        Spec(
            id="web_search",
            name="Web search",
            blurb="Web search",
            category="Research",
            auth="token",
            fields=(
                _f("SERP_API_KEY", "SerpAPI key", hint="serpapi.com/manage-api-key"),
            ),
            env_pattern=None,
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module="orchestrator.tools.web_search",
            tool_func="_web_search",
            probe="web_search",
        ),
        Spec(
            id="image_harvester",
            name="Image harvester",
            blurb="Collected images and metadata",
            category="Research",
            auth="token",
            fields=(
                _f("IMAGE_HARVEST_S3_BUCKET", "S3 bucket", kind="text", required=False, hint=""),
                _f(
                    "IMAGE_HARVEST_STORE_BACKEND",
                    "Store backend",
                    kind="text",
                    required=False,
                    hint="s3, local, or auto",
                ),
                _f(
                    "IMAGE_HARVEST_LOCAL_DIR",
                    "Local directory",
                    kind="text",
                    required=False,
                    hint="",
                ),
                _f(
                    "IMAGE_HARVEST_AWS_ACCOUNT",
                    "AWS account",
                    kind="text",
                    required=False,
                    hint="",
                ),
                _f(
                    "IMAGE_HARVEST_OPENVERSE_CLIENT_ID",
                    "Openverse client ID",
                    required=False,
                    hint="api.openverse.org",
                ),
                _f(
                    "IMAGE_HARVEST_OPENVERSE_CLIENT_SECRET",
                    "Openverse client secret",
                    required=False,
                    hint="api.openverse.org",
                ),
                _f(
                    "IMAGE_HARVEST_EUROPEANA_API_KEY",
                    "Europeana key",
                    required=False,
                    hint="pro.europeana.eu",
                ),
                _f(
                    "IMAGE_HARVEST_SMITHSONIAN_API_KEY",
                    "Smithsonian key",
                    required=False,
                    hint="api.si.edu",
                ),
                _f("IMAGE_HARVEST_NYPL_API_KEY", "NYPL key", required=False, hint="api.repo.nypl.org"),
                _f("IMAGE_HARVEST_FLICKR_API_KEY", "Flickr key", required=False, hint="flickr.com/services"),
            ),
            env_pattern=None,
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module=None,
            tool_func=None,
            probe="image_harvester",
        ),
        Spec(
            id="instagram",
            name="Instagram",
            blurb="Profiles read in the browser",
            category="Research",
            auth="browser",
            fields=(
                _f(
                    "AWS_PERSONAL_ACCESS_KEY_ID",
                    "AWS access key",
                    required=False,
                    hint="used to store harvested profiles",
                ),
                _f(
                    "AWS_PERSONAL_SECRET_ACCESS_KEY",
                    "AWS secret key",
                    required=False,
                    hint="used to store harvested profiles",
                ),
                _f(
                    "IMAGE_HARVEST_S3_BUCKET",
                    "S3 bucket",
                    kind="text",
                    required=False,
                    hint="",
                ),
                _f(
                    "AANYA_BROWSER_CDP",
                    "Browser debug URL",
                    kind="text",
                    required=False,
                    hint="defaults to the automation Chrome",
                ),
            ),
            env_pattern=None,
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module=None,
            tool_func=None,
            probe="instagram",
        ),
        Spec(
            id="whatsapp",
            name="WhatsApp",
            blurb="Chats stored by WhatsApp Desktop",
            category="On this Mac",
            auth="local",
            fields=(),
            env_pattern=None,
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module="orchestrator.tools.whatsapp_local",
            tool_func=None,
            probe="whatsapp",
        ),
        Spec(
            id="teams",
            name="Microsoft Teams",
            blurb="Chats stored by Teams",
            category="On this Mac",
            auth="local",
            fields=(),
            env_pattern=None,
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module="orchestrator.tools.teams_local",
            tool_func=None,
            probe="teams",
        ),
        Spec(
            id="contacts",
            name="Contacts",
            blurb="People in Contacts",
            category="On this Mac",
            auth="local",
            fields=(),
            env_pattern=None,
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module="orchestrator.tools.contacts_integration",
            tool_func=None,
            probe="contacts",
        ),
        Spec(
            id="meetings",
            name="Meetings",
            blurb="Recordings and transcripts",
            category="On this Mac",
            auth="local",
            fields=(
                _f(
                    "AANYA_MEETINGS_DIR",
                    "Meetings directory",
                    kind="text",
                    required=False,
                    hint="defaults to ~/.aanya/meetings",
                ),
                _f(
                    "OPENAI_API_KEY",
                    "OpenAI key",
                    required=False,
                    hint="platform.openai.com/api-keys",
                ),
            ),
            env_pattern=None,
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module="orchestrator.tools.meetings",
            tool_func=None,
            probe="meetings",
        ),
        Spec(
            id="models",
            name="Models",
            blurb="Claude, OpenAI, Gemini, DeepSeek, Grok",
            category="AI & Models",
            auth="token",
            fields=(
                _f("MODEL_PROVIDER", "Active provider", kind="text", required=False, hint="claude, openai, gemini, deepseek, or grok"),
                _f("ANTHROPIC_API_KEY", "Anthropic key", required=False, hint="console.anthropic.com/settings/keys"),
                _f("ANTHROPIC_MODEL", "Anthropic model", kind="text", required=False, hint=""),
                _f("OPENAI_API_KEY", "OpenAI key", required=False, hint="platform.openai.com/api-keys"),
                _f("OPENAI_MODEL", "OpenAI model", kind="text", required=False, hint=""),
                _f("GEMINI_API_KEY", "Gemini key", required=False, hint="aistudio.google.com/apikey"),
                _f("GEMINI_MODEL", "Gemini model", kind="text", required=False, hint=""),
                _f("DEEPSEEK_API_KEY", "DeepSeek key", required=False, hint="platform.deepseek.com/api_keys"),
                _f("DEEPSEEK_MODEL", "DeepSeek model", kind="text", required=False, hint=""),
                _f("DEEPSEEK_BASE_URL", "DeepSeek base URL", kind="text", required=False, hint=""),
                _f("GROK_API_KEY", "Grok key", required=False, hint="console.x.ai"),
                _f("GROK_MODEL", "Grok model", kind="text", required=False, hint=""),
                _f("GROK_BASE_URL", "Grok base URL", kind="text", required=False, hint=""),
            ),
            env_pattern=None,
            docs=None,
            start_auth=False,
            complete_auth=False,
            disconnect=False,
            disconnect_action=None,
            tool_module=None,
            tool_func=None,
            probe="models",
        ),
    ]


def _by_id() -> dict[str, Spec]:
    return {spec.id: spec for spec in _catalog()}


def _require(connector_id: str) -> Spec:
    spec = _by_id().get(connector_id)
    if spec is None:
        raise ConnectorError(404, f"unknown connector '{connector_id}'")
    return spec


# ---------------------------------------------------------------------------
# Env presence and secret scrubbing
# ---------------------------------------------------------------------------


def _env_value(name: str) -> str:
    """The set value for ``name``, matching tools that look up case-insensitively."""
    target = name.upper()
    for key, value in os.environ.items():
        if key.upper() == target and (value or "").strip():
            return value.strip()
    return ""


def _is_set(name: str) -> bool:
    return bool(_env_value(name))


def _vault_mode() -> bool:
    """True when this request is a NON-OWNER on a production (multi-user) server:
    their credentials live in the encrypted vault, never in the server's .env or
    the shared process environment."""
    return deployment.is_production() and not user_scope.is_owner(user_scope.effective_user_id())


def _shared_oauth_app(spec: Spec) -> bool:
    """True when this connector, for THIS caller, signs in through the
    operator's shared OAuth app (Google / Outlook for a non-owner on a
    production server). Such a card asks for NO credentials: one Connect click."""
    return _vault_mode() and spec.id in credentials.PLATFORM_OAUTH_APPS


_SIGN_IN_NOT_ENABLED = {
    "google": "Google sign-in isn't enabled on this server yet.",
    "outlook": "Microsoft sign-in isn't enabled on this server yet.",
}


def _shared_app_view(spec: Spec, accounts: list[dict[str, Any]]) -> dict[str, Any]:
    """Status for a shared-OAuth-app card: unavailable until the operator has
    registered the app; otherwise connected / partial / one-click to connect."""
    if not credentials.platform_oauth_configured(spec.id):
        return _assemble(
            spec, accounts=[], status="unavailable",
            detail=_SIGN_IN_NOT_ENABLED.get(spec.id, "Sign-in isn't enabled on this server yet."),
        )
    if not accounts:
        return _assemble(spec, accounts=[], status="disconnected",
                         detail="Not connected yet. Click Connect to sign in with your account.")
    return _rollup(spec, accounts, partial_detail=f"Some {spec.name} accounts are signed in and some are not.")


def _secret_values() -> list[str]:
    found: list[str] = []
    for key, value in os.environ.items():
        if not value or len(value) < 12:
            continue
        upper = key.upper()
        if upper == "DATABASE_URL" or any(marker in upper for marker in _SECRET_NAME_MARKERS):
            found.append(value)
    if _vault_mode():
        # A non-owner can't see the owner's secrets in their own environment, but
        # an upstream error could still echo one back — scrub the server's too.
        found.extend(credentials.all_secret_values())
    found.sort(key=len, reverse=True)
    return found


def _scrub_text(text: str) -> str:
    if not text:
        return text
    for secret in _secret_values():
        if secret in text:
            text = text.replace(secret, "[redacted]")
    return text


def _scrub(obj: Any) -> Any:
    if isinstance(obj, str):
        return _scrub_text(obj)
    if isinstance(obj, list):
        return [_scrub(item) for item in obj]
    if isinstance(obj, dict):
        return {key: _scrub(value) for key, value in obj.items()}
    return obj


def _public_error(exc: BaseException) -> str:
    text = _scrub_text(str(exc).split("\n", 1)[0].strip())
    return text[:240] or "status check failed"


# ---------------------------------------------------------------------------
# Tool calls
# ---------------------------------------------------------------------------


def _call_tool(module: str, func: str, **kwargs: Any) -> str:
    mod = importlib.import_module(module)
    raw = getattr(mod, func)(**kwargs)
    if not isinstance(raw, str):
        raise ConnectorError(502, "the connector returned an unexpected result")
    return raw


def _tool_failure(raw: str) -> str | None:
    """A plain sentence when ``raw`` is a tool error, else None.

    Several tools prefix failures with ``error:`` and some also append a
    JSON body. The sentence is the first line, with the prefix removed,
    and is scrubbed by the caller before it is shown.
    """
    text = (raw or "").strip()
    if not text:
        return "the connector returned an empty response"
    if text.startswith("error:") or text.startswith("refused:"):
        first = text.split("\n", 1)[0]
        message = first.split(":", 1)[1].strip() if ":" in first else first
        return message or "the connector refused the request"
    if text.startswith("{") or text.startswith("["):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            return None
        if isinstance(obj, dict) and (obj.get("ok") is False or obj.get("success") is False):
            return str(obj.get("error") or obj.get("summary") or "the connector reported a failure")
    return None


def _payload(raw: str) -> dict[str, Any]:
    """Parse a tool's JSON envelope. Raises ConnectorError on a tool failure."""
    failure = _tool_failure(raw)
    if failure:
        raise ConnectorError(502, _scrub_text(failure))
    text = (raw or "").strip()
    start = text.find("{")
    if start < 0:
        raise ConnectorError(502, "the connector did not return a status")
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as exc:
        raise ConnectorError(502, "the connector returned unreadable status") from exc
    if not isinstance(obj, dict):
        raise ConnectorError(502, "the connector returned unreadable status")
    data = obj.get("data")
    if isinstance(data, dict):
        return data
    return obj


def _acct(
    name: str,
    identity: str | None,
    state: str,
    detail: str | None,
) -> dict[str, Any]:
    return {
        "name": name,
        "identity": identity or None,
        "state": state if state in {"ok", "expired", "error"} else "error",
        "detail": detail,
    }


def _suffix_meta(env_name: str) -> tuple[str, str, bool]:
    """label, kind, required — for an account-scoped env var we discovered."""
    upper = env_name.upper()
    text_suffixes = ("REDIRECT_URI", "REDIRECT_URL", "API_URL", "REGION", "ROLE_ARN", "EXTERNAL_ID", "BASE_URL")
    kind = "text" if upper.endswith(text_suffixes) else "secret"
    required = kind == "secret" and not upper.endswith(
        ("CLIENT_SECRET", "SESSION_TOKEN", "API_SECRET")
    )
    # CLIENT_SECRET is optional on Outlook; API_SECRET is required on GoDaddy
    # named accounts. Required is only a hint for the form — a missing
    # optional secret still shows. Keep API_SECRET required.
    if upper.endswith("_API_SECRET") or upper.endswith("_SECRET_ACCESS_KEY"):
        required = True
    if upper.endswith("_CLIENT_SECRET") or upper.endswith("_SESSION_TOKEN"):
        required = False
    label = env_name.replace("_", " ").lower()
    return label, kind, required


def _fields_for(spec: Spec) -> list[dict[str, Any]]:
    if _shared_oauth_app(spec):
        return []  # the app's id/secret belong to the operator, never asked of a user
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for field in spec.fields:
        out.append(
            {
                "env": field.env,
                "label": field.label,
                "kind": field.kind,
                "required": field.required,
                "is_set": _is_set(field.env),
                "hint": field.hint,
                "placeholder": field.placeholder,
            }
        )
        seen.add(field.env.upper())
    if spec.env_pattern:
        pattern = re.compile(spec.env_pattern)
        for key in sorted(os.environ):
            if key.upper() in seen or not pattern.match(key):
                continue
            if not (os.environ.get(key) or "").strip():
                continue
            label, kind, required = _suffix_meta(key)
            out.append(
                {
                    "env": key,
                    "label": label,
                    "kind": kind,
                    "required": required,
                    "is_set": True,
                    "hint": "",
                    "placeholder": "",
                }
            )
            seen.add(key.upper())
    return out


def _actions(spec: Spec) -> dict[str, bool]:
    return {
        "start_auth": spec.start_auth,
        "complete_auth": spec.complete_auth,
        "set_credentials": (bool(spec.fields) or bool(spec.env_pattern)) and not _shared_oauth_app(spec),
        "disconnect": spec.disconnect,
    }


def _assemble(
    spec: Spec,
    *,
    accounts: list[dict[str, Any]],
    status: str,
    detail: str | None,
) -> dict[str, Any]:
    if status not in _STATUSES:
        status = "error"
        detail = detail or "status check failed"
    if status == "connected":
        detail = None
    elif not detail:
        detail = "This connector is not ready."
    view = {
        "id": spec.id,
        "name": spec.name,
        "blurb": spec.blurb,
        "category": spec.category,
        "auth": spec.auth,
        "status": status,
        "status_detail": _scrub_text(detail) if detail else None,
        "accounts": accounts,
        "fields": _fields_for(spec),
        "actions": _actions(spec),
        "docs": spec.docs,
    }
    return _scrub(view)


def _rollup(
    spec: Spec,
    accounts: list[dict[str, Any]],
    *,
    unavailable: str | None = None,
    empty_detail: str | None = None,
    partial_detail: str | None = None,
) -> dict[str, Any]:
    """Turn accounts + which required fields are set into one status.

    ``connected`` means usable right now. ``partial`` means something is
    configured but a required piece is still missing. ``error`` means it
    is configured and the check failed. ``unavailable`` is reserved for
    local data this machine does not have.
    """
    if unavailable:
        return _assemble(spec, accounts=accounts, status="unavailable", detail=unavailable)
    fields = _fields_for(spec)
    required_missing = [field["label"] for field in fields if field["required"] and not field["is_set"]]
    any_set = any(field["is_set"] for field in fields)
    ok = [account for account in accounts if account["state"] == "ok"]
    bad = [account for account in accounts if account["state"] != "ok"]
    if ok and not bad and not required_missing:
        return _assemble(spec, accounts=accounts, status="connected", detail=None)
    if ok and (bad or required_missing):
        return _assemble(
            spec,
            accounts=accounts,
            status="partial",
            detail=partial_detail or "Some accounts are ready and some are not.",
        )
    if bad and not ok:
        return _assemble(
            spec,
            accounts=accounts,
            status="error",
            detail=bad[0]["detail"] or "A configured account is not usable.",
        )
    if any_set or accounts:
        return _assemble(
            spec,
            accounts=accounts,
            status="partial",
            detail=partial_detail
            or empty_detail
            or "Something is configured, but it is not usable yet.",
        )
    return _assemble(
        spec,
        accounts=[],
        status="disconnected",
        detail=empty_detail or "Nothing is configured for this connector yet.",
    )


def _safe_accounts_from_list(items: Any, *, authed_key: str | None = None) -> list[dict[str, Any]]:
    accounts: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return accounts
    for item in items:
        if isinstance(item, str):
            accounts.append(_acct(item, None, "ok", None))
            continue
        if not isinstance(item, dict):
            continue
        name = item.get("account_name") or item.get("name") or item.get("label")
        if not name:
            continue
        identity = (
            item.get("identity")
            or item.get("email")
            or item.get("login")
            or item.get("username")
            or item.get("region")
            or item.get("user_id")
        )
        if authed_key and authed_key in item:
            authed = bool(item.get(authed_key))
            state = "ok" if authed else "expired"
            detail = None if authed else "Sign-in has expired or has not finished."
        elif item.get("configured") is False:
            state = "error"
            detail = "This account is missing part of its credentials."
        else:
            state = "ok"
            detail = None
        # identity must be a label, never a key/token field the tool echoed.
        if isinstance(identity, str) and len(identity) > 80:
            identity = None
        accounts.append(_acct(str(name), identity if isinstance(identity, str) else None, state, detail))
    return accounts


# ---------------------------------------------------------------------------
# Per-connector probes. Each one calls the tool's own account listing when
# the tool has one, and degrades to an error view rather than raising.
# ---------------------------------------------------------------------------


def _probe_google_family(spec: Spec) -> dict[str, Any]:
    assert spec.tool_module and spec.tool_func
    data = _payload(_call_tool(spec.tool_module, spec.tool_func, action="list_accounts"))
    configured = bool(data.get("oauth_client_configured"))
    accounts = _safe_accounts_from_list(data.get("accounts"), authed_key="authenticated")
    if _shared_oauth_app(spec):
        return _shared_app_view(spec, accounts)
    if not configured and not accounts:
        return _assemble(
            spec,
            accounts=[],
            status="disconnected",
            detail="The Google OAuth client is not configured.",
        )
    if configured and not accounts:
        return _assemble(
            spec,
            accounts=[],
            status="partial",
            detail="The OAuth client is set, but no account is signed in.",
        )
    return _rollup(spec, accounts, partial_detail="Some Google accounts are signed in and some are not.")


def _probe_outlook(spec: Spec) -> dict[str, Any]:
    assert spec.tool_module and spec.tool_func
    data = _payload(_call_tool(spec.tool_module, spec.tool_func, action="list_accounts"))
    accounts = _safe_accounts_from_list(data.get("accounts"), authed_key="authenticated")
    if _shared_oauth_app(spec):
        return _shared_app_view(spec, accounts)
    if not accounts:
        return _assemble(
            spec,
            accounts=[],
            status="disconnected",
            detail="No Outlook account is configured. Set OUTLOOK_<ACCOUNT>_TENANT_ID and CLIENT_ID.",
        )
    return _rollup(
        spec,
        accounts,
        partial_detail="Some Outlook accounts are signed in and some are not.",
    )


def _probe_notion(spec: Spec) -> dict[str, Any]:
    assert spec.tool_module and spec.tool_func
    raw = _call_tool(spec.tool_module, spec.tool_func, action="list_accounts")
    failure = _tool_failure(raw)
    if failure and "Notion accounts:" not in raw:
        raise ConnectorError(502, _scrub_text(failure))
    accounts: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.startswith("- "):
            continue
        body = line[2:].strip()
        name = body.split()[0] if body else ""
        if not name:
            continue
        identity = None
        me = re.search(r"\bme=(\S+)", body)
        workspace = re.search(r"\bworkspace=(\S+)", body)
        if me:
            identity = me.group(1)
        elif workspace:
            identity = workspace.group(1)
        if "status=error" in body or "api_check=error" in body:
            state, detail = "error", "Notion rejected this account."
        elif "auth=not authenticated" in body:
            state, detail = "expired", "Notion OAuth sign-in is not finished."
        else:
            state, detail = "ok", None
        accounts.append(_acct(name, identity, state, detail))
    if not accounts:
        return _assemble(
            spec,
            accounts=[],
            status="disconnected",
            detail="No Notion account is configured. Set NOTION_<ACCOUNT>_TOKEN or an OAuth client.",
        )
    return _rollup(spec, accounts, partial_detail="Some Notion accounts are usable and some are not.")


def _probe_named_json(spec: Spec, *, empty: str, call_kwargs: dict[str, Any] | None = None) -> dict[str, Any]:
    assert spec.tool_module and spec.tool_func
    kwargs = {"action": "list_accounts"}
    if call_kwargs:
        kwargs.update(call_kwargs)
    data = _payload(_call_tool(spec.tool_module, spec.tool_func, **kwargs))
    accounts = _safe_accounts_from_list(data.get("accounts"))
    if not accounts:
        return _assemble(spec, accounts=[], status="disconnected", detail=empty)
    return _rollup(spec, accounts)


def _probe_github(spec: Spec) -> dict[str, Any]:
    return _probe_named_json(spec, empty="No GitHub token is configured.")


def _probe_render(spec: Spec) -> dict[str, Any]:
    return _probe_named_json(spec, empty="No Render API key is configured.")


def _probe_godaddy(spec: Spec) -> dict[str, Any]:
    assert spec.tool_module and spec.tool_func
    data = _payload(
        _call_tool(spec.tool_module, spec.tool_func, action="list_accounts", environ=dict(os.environ))
    )
    accounts = _safe_accounts_from_list(data.get("accounts"))
    if not accounts:
        return _assemble(spec, accounts=[], status="disconnected", detail="No GoDaddy credentials are configured.")
    return _rollup(spec, accounts, partial_detail="A GoDaddy account is missing its key or secret.")


def _probe_aws(spec: Spec) -> dict[str, Any]:
    assert spec.tool_module and spec.tool_func
    data = _payload(_call_tool(spec.tool_module, spec.tool_func, action="list_accounts"))
    accounts: list[dict[str, Any]] = []
    for item in data.get("env_accounts") or []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        if not label:
            continue
        region = item.get("region") if isinstance(item.get("region"), str) else None
        secret_name = f"AWS_{label}_SECRET_ACCESS_KEY"
        if _is_set(f"AWS_{label}_ACCESS_KEY_ID") and not _is_set(secret_name):
            accounts.append(_acct(label, region, "error", "The access key is set but the secret key is not."))
        else:
            accounts.append(_acct(label, region, "ok", None))
    if data.get("default_chain_credentials_present") and not any(a["name"] == "default" for a in accounts):
        region = data.get("default_region") if isinstance(data.get("default_region"), str) else None
        accounts.insert(0, _acct("default", region, "ok", None))
    seen = {account["name"] for account in accounts}
    for profile in data.get("profiles") or []:
        if not isinstance(profile, dict):
            continue
        name = str(profile.get("name") or "").strip()
        if not name or name in seen:
            continue
        region = profile.get("region") if isinstance(profile.get("region"), str) else None
        accounts.append(_acct(name, region, "ok", None))
        seen.add(name)
    if not accounts:
        return _assemble(spec, accounts=[], status="disconnected", detail="No AWS credentials or profiles are configured.")
    return _rollup(spec, accounts, partial_detail="Some AWS accounts are missing a secret key.")


def _probe_zerodha(spec: Spec) -> dict[str, Any]:
    assert spec.tool_module and spec.tool_func
    data = _payload(_call_tool(spec.tool_module, spec.tool_func, action="list_accounts"))
    accounts: list[dict[str, Any]] = []
    for item in data.get("accounts") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("account_name") or "").strip()
        if not name:
            continue
        # login_status reports user_id and whether a token is cached. The
        # payload also contains the api key — we keep only the two labels.
        try:
            status = _payload(
                _call_tool(
                    spec.tool_module,
                    spec.tool_func,
                    action="login_status",
                    account_name=name,
                )
            )
        except ConnectorError as exc:
            accounts.append(_acct(name, None, "error", exc.message))
            continue
        user_id = status.get("user_id")
        identity = user_id if isinstance(user_id, str) and user_id else None
        if status.get("has_access_token"):
            accounts.append(_acct(name, identity, "ok", None))
        else:
            accounts.append(
                _acct(name, identity, "expired", "The Kite access token is missing. It expires each morning.")
            )
    if not accounts:
        return _assemble(
            spec,
            accounts=[],
            status="disconnected",
            detail="No Zerodha account is configured.",
        )
    return _rollup(spec, accounts, partial_detail="A Zerodha account still needs a fresh login.")


def _probe_entity_research(spec: Spec) -> dict[str, Any]:
    assert spec.tool_module and spec.tool_func
    data = _payload(_call_tool(spec.tool_module, spec.tool_func, action="list_capabilities"))
    keys = data.get("api_keys") if isinstance(data.get("api_keys"), dict) else {}
    accounts: list[dict[str, Any]] = []
    mapping = (
        ("SERPAPI_API_KEY_or_SERP_API_KEY", "search"),
        ("HIBP_API_KEY", "hibp"),
        ("INTELX_API_KEY", "intelx"),
    )
    for key, name in mapping:
        info = keys.get(key)
        if isinstance(info, dict) and info.get("configured"):
            accounts.append(_acct(name, None, "ok", None))
    if not accounts:
        return _assemble(
            spec,
            accounts=[],
            status="disconnected",
            detail="No research API key is set.",
        )
    # Any one source makes that part usable. Missing the others is normal.
    return _assemble(spec, accounts=accounts, status="connected", detail=None)


def _probe_web_search(spec: Spec) -> dict[str, Any]:
    if not _is_set("SERP_API_KEY"):
        return _assemble(spec, accounts=[], status="disconnected", detail="SERP_API_KEY is not set.")
    return _assemble(spec, accounts=[_acct("default", None, "ok", None)], status="connected", detail=None)


def _probe_image_harvester(spec: Spec) -> dict[str, Any]:
    accounts: list[dict[str, Any]] = []
    if _is_set("IMAGE_HARVEST_S3_BUCKET"):
        accounts.append(_acct("s3", None, "ok", None))
    if _is_set("IMAGE_HARVEST_LOCAL_DIR"):
        accounts.append(_acct("local", None, "ok", None))
    source_keys = (
        "IMAGE_HARVEST_EUROPEANA_API_KEY",
        "IMAGE_HARVEST_SMITHSONIAN_API_KEY",
        "IMAGE_HARVEST_NYPL_API_KEY",
        "IMAGE_HARVEST_FLICKR_API_KEY",
        "IMAGE_HARVEST_OPENVERSE_CLIENT_ID",
    )
    for key in source_keys:
        if _is_set(key):
            accounts.append(_acct(key.removeprefix("IMAGE_HARVEST_").lower(), None, "ok", None))
    if not accounts:
        return _assemble(
            spec,
            accounts=[],
            status="disconnected",
            detail="Image storage and source keys are not configured.",
        )
    return _assemble(spec, accounts=accounts, status="connected", detail=None)


def _probe_instagram(spec: Spec) -> dict[str, Any]:
    if sys.platform != "darwin":
        return _assemble(
            spec,
            accounts=[],
            status="unavailable",
            detail="Instagram is read through the Mac browser, which this machine does not have.",
        )
    profile = Path.home() / ".aanya" / "chrome-profile"
    has_profile = profile.is_dir()
    has_store = _is_set("AWS_PERSONAL_ACCESS_KEY_ID") and _is_set("AWS_PERSONAL_SECRET_ACCESS_KEY")
    if has_profile and has_store:
        return _assemble(
            spec,
            accounts=[_acct("browser", "automation Chrome", "ok", None)],
            status="connected",
            detail=None,
        )
    if has_profile or has_store:
        return _assemble(
            spec,
            accounts=[_acct("browser", "automation Chrome" if has_profile else None, "ok", None)]
            if has_profile
            else [],
            status="partial",
            detail="The browser profile or the S3 credentials are missing.",
        )
    return _assemble(
        spec,
        accounts=[],
        status="disconnected",
        detail="The automation browser profile is not on this Mac yet.",
    )


def _probe_whatsapp(spec: Spec) -> dict[str, Any]:
    if sys.platform != "darwin":
        return _assemble(
            spec,
            accounts=[],
            status="unavailable",
            detail="WhatsApp Desktop chats are only available on this Mac.",
        )
    from orchestrator.tools.whatsapp_local import find_chat_storage

    path = find_chat_storage()
    if path is None:
        return _assemble(
            spec,
            accounts=[],
            status="unavailable",
            detail="WhatsApp Desktop's chat database is not on this Mac.",
        )
    return _assemble(
        spec,
        accounts=[_acct("desktop", None, "ok", None)],
        status="connected",
        detail=None,
    )


def _probe_teams(spec: Spec) -> dict[str, Any]:
    if sys.platform != "darwin":
        return _assemble(
            spec,
            accounts=[],
            status="unavailable",
            detail="Teams chats are only available on this Mac.",
        )
    from orchestrator.tools.teams_local import _discover_profiles

    profiles = _discover_profiles()
    if not profiles:
        return _assemble(
            spec,
            accounts=[],
            status="unavailable",
            detail="The Teams cache is not on this Mac.",
        )
    accounts = [
        _acct(profile.label, profile.origin_host, "ok", None) for profile in profiles
    ]
    return _assemble(spec, accounts=accounts, status="connected", detail=None)


def _probe_contacts(spec: Spec) -> dict[str, Any]:
    if sys.platform != "darwin":
        return _assemble(
            spec,
            accounts=[],
            status="unavailable",
            detail="Contacts are only available on this Mac.",
        )
    from orchestrator.tools.contacts_integration import find_abcddb_paths

    paths = find_abcddb_paths()
    if not paths:
        return _assemble(
            spec,
            accounts=[],
            status="unavailable",
            detail="The Contacts database is not on this Mac.",
        )
    accounts = [_acct(path.parent.name, path.name, "ok", None) for path in paths[:12]]
    return _assemble(spec, accounts=accounts, status="connected", detail=None)


def _postgres_reachable() -> tuple[bool, str | None]:
    """Whether meetings' database answers. The DSN itself is never returned."""
    if not _is_set("DATABASE_URL"):
        return False, None
    try:
        from . import db as _db

        conn = _db.connect(_env_value("DATABASE_URL"), connect_timeout=2, pool_timeout=2)
        conn.close()
        return True, None
    except Exception as exc:  # noqa: BLE001 — status must degrade, not raise
        return False, _public_error(exc)


def _probe_meetings(spec: Spec) -> dict[str, Any]:
    from orchestrator.tools.meetings import _meetings_home

    home = _meetings_home()
    has_dir = home.is_dir()
    db_ok, db_error = _postgres_reachable()
    accounts: list[dict[str, Any]] = []
    if has_dir:
        accounts.append(_acct("files", None, "ok", None))
    if db_ok:
        accounts.append(_acct("database", None, "ok", None))
    elif _is_set("DATABASE_URL"):
        accounts.append(_acct("database", None, "error", db_error or "Postgres did not answer."))
    if db_ok:
        return _assemble(spec, accounts=accounts, status="connected", detail=None)
    if accounts and any(account["state"] == "error" for account in accounts):
        return _assemble(
            spec,
            accounts=accounts,
            status="error",
            detail=db_error or "The meetings database is configured but not reachable.",
        )
    if has_dir:
        return _assemble(
            spec,
            accounts=accounts,
            status="partial",
            detail="Meeting files are on disk, but the database is not configured.",
        )
    return _assemble(
        spec,
        accounts=[],
        status="disconnected",
        detail="Meetings storage is not configured.",
    )


_MODEL_ACCOUNTS = (
    ("claude", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "claude-sonnet-5"),
    ("openai", "OPENAI_API_KEY", "OPENAI_MODEL", "gpt-4o"),
    ("gemini", "GEMINI_API_KEY", "GEMINI_MODEL", "gemini-3.6-flash"),
    ("deepseek", "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "deepseek-chat"),
    ("grok", "GROK_API_KEY", "GROK_MODEL", "grok-4.7"),
)

# Live check for Grok only. The other model accounts stay key-presence, which
# is what this card already did; Grok's status has to reflect a real probe.
_GROK_PROBE_TIMEOUT_S = 5.0


def _probe_grok_live() -> tuple[str, str | None]:
    """Ask xAI ``GET /models``. ``("ok", None)`` or ``("error", message)``.

    The message never includes the key. A non-200 or a body that is not the
    models list is an error, not "connected".
    """
    key = _env_value("GROK_API_KEY")
    if not key:
        return "error", "GROK_API_KEY is not set."
    base = (_env_value("GROK_BASE_URL") or "https://api.x.ai/v1").rstrip("/")
    req = urllib.request.Request(base + "/models", method="GET")
    req.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(req, timeout=_GROK_PROBE_TIMEOUT_S) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read(8192)
    except urllib.error.HTTPError as exc:
        return "error", f"Grok models probe failed: HTTP {exc.code}."
    except Exception as exc:  # noqa: BLE001 — status must degrade, not raise
        return "error", _public_error(exc)
    if status != 200:
        return "error", f"Grok models probe failed: HTTP {status}."
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return "error", "Grok models probe returned a non-JSON body."
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return "error", "Grok models probe returned an unexpected body."
    return "ok", None


def _probe_models(spec: Spec) -> dict[str, Any]:
    active = (_env_value("MODEL_PROVIDER") or "claude").lower()
    accounts: list[dict[str, Any]] = []
    active_ready = False
    for name, key_env, model_env, default_model in _MODEL_ACCOUNTS:
        if not _is_set(key_env):
            continue
        model = _env_value(model_env) or default_model
        if name == "grok":
            state, detail = _probe_grok_live()
        else:
            state, detail = "ok", None
        accounts.append(_acct(name, model, state, detail))
        if name == active and state == "ok":
            active_ready = True
    if active == "grok":
        grok = next((account for account in accounts if account["name"] == "grok"), None)
        if grok is not None and grok["state"] != "ok":
            return _assemble(
                spec,
                accounts=accounts,
                status="error",
                detail=grok["detail"] or "Grok did not answer.",
            )
    if active_ready:
        return _assemble(spec, accounts=accounts, status="connected", detail=None)
    if accounts:
        return _assemble(
            spec,
            accounts=accounts,
            status="partial",
            detail=f"MODEL_PROVIDER is {active}, and that provider's API key is not set.",
        )
    return _assemble(spec, accounts=[], status="disconnected", detail="No model provider API key is set.")


def _probe_trello(spec: Spec) -> dict[str, Any]:
    key_set = _is_set("TRELLO_API_KEY")
    token_set = _is_set("TRELLO_API_TOKEN")
    if key_set and token_set:
        return _assemble(
            spec,
            accounts=[_acct("default", None, "ok", None)],
            status="connected",
            detail=None,
        )
    if key_set or token_set:
        return _assemble(
            spec,
            accounts=[],
            status="partial",
            detail="Trello needs both the API key and the token.",
        )
    return _assemble(spec, accounts=[], status="disconnected", detail="Trello credentials are not set.")


_PROBES: dict[str, Callable[[Spec], dict[str, Any]]] = {
    "google": _probe_google_family,
    "outlook": _probe_outlook,
    "notion": _probe_notion,
    "trello": _probe_trello,
    "github": _probe_github,
    "render": _probe_render,
    "godaddy": _probe_godaddy,
    "aws": _probe_aws,
    "zerodha": _probe_zerodha,
    "entity_research": _probe_entity_research,
    "web_search": _probe_web_search,
    "image_harvester": _probe_image_harvester,
    "instagram": _probe_instagram,
    "whatsapp": _probe_whatsapp,
    "teams": _probe_teams,
    "contacts": _probe_contacts,
    "meetings": _probe_meetings,
    "models": _probe_models,
}


def _view(spec: Spec) -> dict[str, Any]:
    probe = _PROBES[spec.probe]
    return probe(spec)


def _safe_view(spec: Spec) -> dict[str, Any]:
    try:
        return _view(spec)
    except ConnectorError as exc:
        return _assemble(spec, accounts=[], status="error", detail=exc.message)
    except Exception as exc:  # noqa: BLE001 — one connector must not sink the list
        return _assemble(spec, accounts=[], status="error", detail=_public_error(exc))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def list_connectors() -> dict[str, Any]:
    """Every connector's current status. Never raises.

    Probes run together and each one gives up after ``_PROBE_TIMEOUT_S``.
    A hung tool becomes that card's ``error`` status; the rest still return.
    The pool is not waited on at shutdown — a stuck upstream must not hold
    the request open after the deadline (same reason consult avoids
    ``Executor.shutdown(wait=True)``).
    """
    specs = _catalog()
    views: list[dict[str, Any] | None] = [None] * len(specs)
    # One shared deadline. Waiting out the timeout on each future in turn
    # would let a handful of slow upstreams add up to a minute.
    deadline = time.monotonic() + _PROBE_TIMEOUT_S
    pool = ThreadPoolExecutor(max_workers=max(1, len(specs)), thread_name_prefix="connector")
    # Each probe runs in a COPY of this request's context so a non-owner's probes
    # see their own environment/files, not the owner's.
    futures = [pool.submit(contextvars.copy_context().run, _safe_view, spec) for spec in specs]
    try:
        for index, (spec, future) in enumerate(zip(specs, futures)):
            remaining = deadline - time.monotonic()
            try:
                if remaining <= 0 and not future.done():
                    views[index] = _assemble(
                        spec,
                        accounts=[],
                        status="error",
                        detail="Status check timed out.",
                    )
                    continue
                views[index] = future.result(timeout=max(0.0, remaining))
            except FuturesTimeout:
                views[index] = _assemble(
                    spec,
                    accounts=[],
                    status="error",
                    detail="Status check timed out.",
                )
            except Exception as exc:  # noqa: BLE001
                views[index] = _assemble(spec, accounts=[], status="error", detail=_public_error(exc))
    finally:
        pool.shutdown(wait=False)
    return {
        "connectors": [view for view in views if view is not None],
        "generated_at": _now(),
    }


def connector_view(connector_id: str) -> dict[str, Any]:
    spec = _require(connector_id)
    try:
        return _view(spec)
    except ConnectorError as exc:
        return _assemble(spec, accounts=[], status="error", detail=exc.message)
    except Exception as exc:  # noqa: BLE001
        return _assemble(spec, accounts=[], status="error", detail=_public_error(exc))


# ---------------------------------------------------------------------------
# OAuth start / complete — drive the tool, do not reimplement it
# ---------------------------------------------------------------------------


def _account_or(spec: Spec, account_name: str | None, default: str) -> str:
    name = (account_name or "").strip()
    return name or default


def _require_shared_app_ready(spec: Spec) -> None:
    if _shared_oauth_app(spec) and not credentials.platform_oauth_configured(spec.id):
        raise ConnectorError(503, _SIGN_IN_NOT_ENABLED.get(spec.id, "Sign-in isn't enabled on this server yet."))


def start_auth(connector_id: str, account_name: str | None) -> dict[str, Any]:
    spec = _require(connector_id)
    if not spec.start_auth:
        raise ConnectorError(409, f"{spec.name} cannot start a browser sign-in from the app.")
    _require_shared_app_ready(spec)
    if spec.id == "outlook":
        assert spec.tool_module and spec.tool_func
        kwargs: dict[str, Any] = {"action": "start_headless_login"}
        # The owner's named accounts (OUTLOOK_<ACCOUNT>_*) need the real name; a
        # shared-app user's account is just a label, defaulting to "default".
        name = _account_or(spec, account_name, "default" if _shared_oauth_app(spec) else "")
        if name:
            kwargs["account_name"] = name
        raw = _call_tool(spec.tool_module, spec.tool_func, **kwargs)
        failure = _tool_failure(raw)
        if failure:
            raise ConnectorError(502, _scrub_text(failure))
        data = _payload(raw)
        url = data.get("auth_url")
        if not isinstance(url, str) or not url.startswith("http"):
            raise ConnectorError(502, "Sign-in did not return a link to open.")
        returned = data.get("account_name") if isinstance(data.get("account_name"), str) else name
        return {
            "mode": "paste_back",
            "auth_url": url,
            "instructions": _PASTE_INSTRUCTIONS,
            "account_name": returned,
        }
    if spec.id == "google":
        name = _account_or(spec, account_name, "default")
        assert spec.tool_module and spec.tool_func
        raw = _call_tool(
            spec.tool_module,
            spec.tool_func,
            action="start_headless_login",
            account_name=name,
        )
        failure = _tool_failure(raw)
        if failure:
            raise ConnectorError(502, _scrub_text(failure))
        data = _payload(raw)
        url = data.get("auth_url")
        if not isinstance(url, str) or not url.startswith("http"):
            raise ConnectorError(502, "Sign-in did not return a link to open.")
        returned = data.get("account_name") if isinstance(data.get("account_name"), str) else name
        return {
            "mode": "paste_back",
            "auth_url": url,
            "instructions": _PASTE_INSTRUCTIONS,
            "account_name": returned,
        }
    if spec.id == "zerodha":
        name = _account_or(spec, account_name, "aanya")
        assert spec.tool_module and spec.tool_func
        raw = _call_tool(
            spec.tool_module,
            spec.tool_func,
            action="login_url",
            account_name=name,
        )
        failure = _tool_failure(raw)
        if failure:
            raise ConnectorError(502, _scrub_text(failure))
        data = _payload(raw)
        url = data.get("login_url")
        if not isinstance(url, str) or not url.startswith("http"):
            raise ConnectorError(502, "Zerodha did not return a login link.")
        # The Kite login URL carries the api key as a query parameter — that
        # is how Kite's own login works, and stripping it would make the link
        # useless. The api secret is not part of the URL and is not returned.
        return {
            "mode": "paste_back",
            "auth_url": url,
            "instructions": _PASTE_INSTRUCTIONS,
            "account_name": name,
        }
    raise ConnectorError(409, f"{spec.name} cannot start a browser sign-in from the app.")


def complete_auth(connector_id: str, callback: str | None, account_name: str | None) -> dict[str, Any]:
    spec = _require(connector_id)
    if not spec.complete_auth:
        raise ConnectorError(409, f"{spec.name} cannot finish a browser sign-in from the app.")
    pasted = (callback or "").strip()
    if not pasted:
        raise ConnectorError(400, "callback is required")
    _require_shared_app_ready(spec)
    if spec.id == "outlook":
        assert spec.tool_module and spec.tool_func
        okw: dict[str, Any] = {"action": "complete_headless_login", "callback": pasted}
        oname = _account_or(spec, account_name, "default" if _shared_oauth_app(spec) else "")
        if oname:
            okw["account_name"] = oname
        raw = _call_tool(spec.tool_module, spec.tool_func, **okw)
        failure = _tool_failure(raw)
        if failure:
            return {"ok": False, "error": _scrub_text(failure)}
        view = connector_view(spec.id)
        return {"ok": True, "accounts": view["accounts"]}
    if spec.id == "google":
        assert spec.tool_module and spec.tool_func
        kwargs: dict[str, Any] = {"action": "complete_headless_login", "callback": pasted}
        if account_name and account_name.strip():
            kwargs["account_name"] = account_name.strip()
        raw = _call_tool(spec.tool_module, spec.tool_func, **kwargs)
        failure = _tool_failure(raw)
        if failure:
            return {"ok": False, "error": _scrub_text(failure)}
        view = connector_view(spec.id)
        return {"ok": True, "accounts": view["accounts"]}
    if spec.id == "zerodha":
        name = _account_or(spec, account_name, "aanya")
        assert spec.tool_module and spec.tool_func
        raw = _call_tool(
            spec.tool_module,
            spec.tool_func,
            action="exchange",
            account_name=name,
            request_token=pasted,
            callback_url=pasted,
        )
        failure = _tool_failure(raw)
        if failure:
            return {"ok": False, "error": _scrub_text(failure)}
        view = connector_view(spec.id)
        return {"ok": True, "accounts": view["accounts"]}
    raise ConnectorError(409, f"{spec.name} cannot finish a browser sign-in from the app.")


def _vault_names_for(spec: Spec, account_name: str | None) -> list[str]:
    """The caller's vault entries that belong to this connector (and, for
    per-account connectors, to the named account)."""
    fields = {f.env.upper() for f in spec.fields}
    account = (account_name or "").strip().upper()
    out = []
    for name in credentials.names():
        if spec.env_pattern and re.match(spec.env_pattern, name, re.I):
            if not account or f"_{account}_" in name:
                out.append(name)
        elif name in fields and (not spec.env_pattern or not account):
            out.append(name)
    return out


def _disconnect_vault(spec: Spec, account_name: str | None) -> dict[str, Any]:
    """Non-owner on a production server: drop their cached sign-in (the tool
    removes the token file from THEIR private directory) and their stored
    credentials for this connector. Never touches the server .env."""
    name = (account_name or "").strip()
    if spec.disconnect and spec.disconnect_action and spec.tool_module and spec.tool_func and name:
        try:
            _call_tool(spec.tool_module, spec.tool_func, action=spec.disconnect_action, account_name=name)
        except Exception:  # noqa: BLE001 — best effort; the vault entries still go
            pass
    removed = credentials.delete_matching(lambda n: n in _vault_names_for(spec, name))
    return {"ok": True, "removed": removed, "status": connector_view(spec.id)}


def disconnect(connector_id: str, account_name: str | None) -> dict[str, Any]:
    spec = _require(connector_id)
    if _vault_mode():
        return _disconnect_vault(spec, account_name)
    if not spec.disconnect or not spec.disconnect_action or not spec.tool_module or not spec.tool_func:
        return {
            "ok": False,
            "error": (
                f"{spec.name} has no per-account disconnect. "
                "Its credentials stay in the environment until you remove them."
            ),
        }
    name = (account_name or "").strip()
    if not name:
        raise ConnectorError(400, "account_name is required")
    raw = _call_tool(
        spec.tool_module,
        spec.tool_func,
        action=spec.disconnect_action,
        account_name=name,
    )
    failure = _tool_failure(raw)
    if failure:
        return {"ok": False, "error": _scrub_text(failure)}
    return {"ok": True, "status": connector_view(spec.id)}


# ---------------------------------------------------------------------------
# Credentials: running process + the repo .env, values never echoed
# ---------------------------------------------------------------------------


def env_path() -> Path:
    """The env file credentials are persisted to.

    ``AANYA_CONNECTORS_ENV_FILE`` overrides it so tests can write a temp
    file. Unset, this is the repo ``.env`` the server already loads.
    """
    override = (os.environ.get("AANYA_CONNECTORS_ENV_FILE") or "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[1] / ".env"


def _allowed_env(spec: Spec, key: str) -> bool:
    if any(field.env.upper() == key.upper() for field in spec.fields):
        return True
    if spec.env_pattern and re.match(spec.env_pattern, key):
        return True
    return False


def _split_rhs(rhs: str) -> tuple[str, str]:
    """Split ``value[# comment]`` without eating a quoted value."""
    if not rhs:
        return "", ""
    if rhs.startswith('"'):
        index = 1
        while index < len(rhs):
            if rhs[index] == "\\" and index + 1 < len(rhs):
                index += 2
                continue
            if rhs[index] == '"':
                return rhs[: index + 1], rhs[index + 1 :]
            index += 1
        return rhs, ""
    if rhs.startswith("'"):
        index = rhs.find("'", 1)
        if index != -1:
            return rhs[: index + 1], rhs[index + 1 :]
        return rhs, ""
    comment_at = rhs.find(" #")
    if comment_at != -1:
        return rhs[:comment_at], rhs[comment_at:]
    return rhs, ""


def _format_new_value(value: str) -> str:
    if value == "" or re.search(r"[\s#\"'\\]", value):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _quote_like(old_token: str, value: str) -> str:
    token = old_token.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
        quote = token[0]
        if quote == "'" and "'" not in value:
            return f"'{value}'"
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return _format_new_value(value)


def apply_env_text(text: str, updates: dict[str, str]) -> str:
    """Replace or append keys. Every other line, including comments, stays put."""
    remaining = dict(updates)
    lines = text.splitlines(keepends=True)
    new_lines: list[str] = []
    for line in lines:
        if line.endswith("\r\n"):
            body, newline = line[:-2], "\r\n"
        elif line.endswith("\n"):
            body, newline = line[:-1], "\n"
        elif line.endswith("\r"):
            body, newline = line[:-1], "\r"
        else:
            body, newline = line, ""
        stripped = body.lstrip()
        if stripped.startswith("#") or not remaining:
            new_lines.append(line)
            continue
        replaced = False
        for key in list(remaining):
            match = re.match(
                rf"^(\s*(?:export\s+)?)({re.escape(key)})(\s*=\s*)(.*)$",
                body,
                flags=re.IGNORECASE,
            )
            if not match:
                continue
            prefix, found, equals, rhs = match.groups()
            _old, comment = _split_rhs(rhs)
            rendered = _quote_like(_old, remaining.pop(key))
            # Keep the key's existing spelling and position; only the value moves.
            new_lines.append(f"{prefix}{found}{equals}{rendered}{comment}{newline}")
            replaced = True
            break
        if not replaced:
            new_lines.append(line)
    if remaining:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] = new_lines[-1] + "\n"
        elif not new_lines and text == "":
            pass
        for key, value in remaining.items():
            new_lines.append(f"{key}={_format_new_value(value)}\n")
    return "".join(new_lines)


def _set_credentials_vault(spec: Spec, cleaned: dict[str, str]) -> dict[str, Any]:
    """Non-owner on a production server: encrypt into THIS user's vault. The
    server .env and the shared process environment are never written."""
    for key in cleaned:
        if credentials.classify(key) != credentials.INTEGRATION:
            raise ConnectorError(403, f"{key} is managed by the platform and can't be set here.")
    if not credentials.vault_enabled():
        raise ConnectorError(503, "Saving credentials isn't available on this server yet.")
    try:
        for key, value in cleaned.items():
            credentials.set(key, value)
    except credentials.VaultError as exc:
        raise ConnectorError(502, "could not save credentials") from None
    # Names only. The values are in the vault, not the reply.
    return {"ok": True, "set": list(cleaned), "status": connector_view(spec.id)}


def set_credentials(connector_id: str, values: dict[str, Any]) -> dict[str, Any]:
    spec = _require(connector_id)
    if not isinstance(values, dict) or not values:
        raise ConnectorError(400, "values must list the credentials to set")
    cleaned: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not key.strip():
            raise ConnectorError(400, "malformed body")
        if not _allowed_env(spec, key):
            raise ConnectorError(400, f"{key} is not a credential for this connector")
        if not isinstance(value, str) or not value.strip():
            raise ConnectorError(400, f"{key} cannot be empty")
        if "\n" in value or "\r" in value:
            raise ConnectorError(400, f"{key} cannot contain a newline")
        cleaned[key] = value
    if _vault_mode():
        return _set_credentials_vault(spec, cleaned)
    path = env_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    original = path.read_text(encoding="utf-8") if path.is_file() else ""
    if path.is_file():
        backup = path.with_name(path.name + ".bak")
        backup.write_bytes(path.read_bytes())
    updated = apply_env_text(original, cleaned)
    temporary = path.with_name(path.name + ".connectors-tmp")
    temporary.write_text(updated, encoding="utf-8")
    os.replace(temporary, path)
    for key, value in cleaned.items():
        os.environ[key] = value
    # Names only. The values are in the process and the file, not the reply.
    return {"ok": True, "set": list(cleaned), "status": connector_view(spec.id)}

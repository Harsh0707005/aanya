"""Transactional email layer — soft-fail notifications via Resend.

Sends invite/approval/decline/download emails through Resend's HTTP API
using only the standard library (`urllib.request` + `json`). No third-party
SDK, so a missing key or a network blip can never take production down via
a dependency install failure.

**Env-var scheme** (the same multi-account convention as
`aws_integration.py`):

- Preferred/default: ``RESEND_API_KEY``
- Per-account: ``RESEND_<ACCOUNT>_API_KEY`` (e.g. ``RESEND_DOITAANYA_API_KEY``)
- Sender: ``AANYA_EMAIL_FROM`` (default ``aanya <hello@doitaanya.com>``)
- Optional reply-to: ``AANYA_EMAIL_REPLY_TO`` (omitted from the payload when unset)

**Soft-fail rule (the single most important contract).** A missing/empty key,
a network error, an HTTP error, or a bad JSON body must NEVER raise out of
``send_*`` / ``emit``. Log one clear ``[notify]`` line to stderr and return
an error/skipped envelope. Signup and approval must succeed even when email
is completely unavailable.

**Event → template mapping** (exact names later tasks hook on):

- ``user.signup_pending`` / ``user.signup_auto_approved`` → signup_received
- ``user.approved`` → approved
- ``user.declined`` → declined
- ``desktop.download_requested`` → download_link
- ``desktop.version_released`` → new_version (fired by ``release_notices``)

**``desktop.download_requested`` is deliberately NOT wired yet.** The
marketing site is a static export with no server-side code, and there is no
existing backend event for "someone asked for the download". Adding a public
unauthenticated send endpoint would be an open email-spam/abuse vector, so
the trigger needs a deliberate design (authenticated endpoint or
verified-email flow) — out of scope for this pass. The template and
``send_download_link`` / event registration exist so a follow-up can wire
them without reinventing the email path.

**Go-live steps** (when the dedicated doitaanya.com Resend account exists):

1. Set ``RESEND_API_KEY`` (or ``RESEND_DOITAANYA_API_KEY``) in ``.env``.
2. Verify the ``doitaanya.com`` sending domain in the Resend dashboard
   (DNS records Resend provides).
3. Optionally set ``AANYA_EMAIL_FROM`` / ``AANYA_EMAIL_REPLY_TO``.
4. Confirm with a real send (e.g. a pending signup of your own test email).

Until then, leave the keys blank — email is a logged no-op.
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

_RESEND_URL = "https://api.resend.com/emails"
_DEFAULT_FROM = "aanya <hello@doitaanya.com>"
_TIMEOUT_SECONDS = 10
_BODY_LOG_LIMIT = 400
# Cloudflare in front of api.resend.com returns HTTP 403 error 1010
# (browser_signature_banned) for urllib's default User-Agent, so we must
# send an explicit app User-Agent.
_USER_AGENT = "aanya-notify/1.0 (+https://doitaanya.com)"

# Injected HTTP seam — tests replace this so no real network is ever hit.
# Signature: (api_key: str, payload: dict) -> dict (parsed JSON response).
_SENDER: Callable[[str, dict], dict] | None = None


def set_sender(fn: Callable[[str, dict], dict] | None) -> None:
    """Install a fake sender for tests. ``fn(api_key, payload) -> dict``.

    Injecting a fake sender is the intended test seam — production code
    leaves this unset and uses the real urllib POST.
    """
    global _SENDER
    _SENDER = fn


def reset_sender() -> None:
    """Restore the real urllib sender (clear any test injection)."""
    global _SENDER
    _SENDER = None


def _env_var_for_account(account: str) -> str:
    return f"RESEND_{account.strip().upper()}_API_KEY"


def _env_get(env: dict, name: str) -> str:
    """Case-insensitive env lookup; blank/whitespace → empty string."""
    target = name.upper()
    for k, v in env.items():
        if str(k).upper() == target:
            return (v or "").strip()
    return ""


def _discover_accounts(env: dict) -> list[str]:
    """Account labels from ``RESEND_<ACCOUNT>_API_KEY`` (non-blank values).

    ``RESEND_API_KEY`` itself is not an account — it's the preferred default.
    """
    names: set[str] = set()
    for k, v in env.items():
        if not (v or "").strip():
            continue
        ku = str(k).upper()
        if ku == "RESEND_API_KEY":
            continue
        m = re.fullmatch(r"RESEND_([A-Z0-9_]+)_API_KEY", ku)
        if m:
            names.add(m.group(1).lower())
    return sorted(names)


def resolve_api_key(
    account_name: str | None = None,
    environ: dict | None = None,
) -> tuple[str, str] | tuple[None, str]:
    """Return ``(account_label, api_key)`` or ``(None, human_readable_reason)``.

    Resolution order:
      1. Explicit ``account_name`` → that account's ``RESEND_<ACCOUNT>_API_KEY``
      2. ``RESEND_API_KEY`` (preferred/default)
      3. Exactly one ``RESEND_<ACCOUNT>_API_KEY`` set → use it
      4. Otherwise ``not_configured: ...`` naming which vars to set
    """
    env = environ if environ is not None else os.environ

    if account_name is not None and str(account_name).strip():
        account = str(account_name).strip().lower()
        var = _env_var_for_account(account)
        key = _env_get(env, var)
        if not key:
            return None, (
                f"not_configured: no API key for account '{account}'. "
                f"Set {var} in the environment."
            )
        return account, key

    default_key = _env_get(env, "RESEND_API_KEY")
    if default_key:
        return "default", default_key

    accounts = _discover_accounts(env)
    if len(accounts) == 1:
        only = accounts[0]
        key = _env_get(env, _env_var_for_account(only))
        if key:
            return only, key

    if not accounts:
        return None, (
            "not_configured: no Resend API key found. "
            "Set RESEND_API_KEY or RESEND_<ACCOUNT>_API_KEY "
            "(e.g. RESEND_DOITAANYA_API_KEY)."
        )
    return None, (
        "not_configured: multiple Resend accounts configured and no "
        "account_name given; pass account_name or set RESEND_API_KEY. "
        f"Available: {', '.join(accounts)}"
    )


def sender(environ: dict | None = None) -> str:
    """From-address used in every outbound email."""
    env = environ if environ is not None else os.environ
    value = _env_get(env, "AANYA_EMAIL_FROM")
    return value or _DEFAULT_FROM


def reply_to(environ: dict | None = None) -> str | None:
    env = environ if environ is not None else os.environ
    value = _env_get(env, "AANYA_EMAIL_REPLY_TO")
    return value or None


def email_available(environ: dict | None = None) -> tuple[bool, str]:
    """Whether a Resend key is configured, plus the reason string."""
    resolved = resolve_api_key(environ=environ)
    if resolved[0] is None:
        return False, resolved[1]
    return True, f"configured account={resolved[0]}"


def _log(msg: str) -> None:
    print(f"[notify] {msg}", file=sys.stderr)


def _default_http_send(api_key: str, payload: dict) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        _RESEND_URL,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_SECONDS) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        truncated = (err_body or "")[:_BODY_LOG_LIMIT]
        raise RuntimeError(f"HTTP {e.code}: {truncated or e.reason}") from e


def send_email(
    to: str,
    subject: str,
    html: str,
    text: str | None = None,
    account_name: str | None = None,
    bcc: list[str] | None = None,
    cc: list[str] | None = None,
) -> dict:
    """Low-level send. Never raises — returns an ok/skipped/error envelope.
    ``bcc`` / ``cc`` (optional) are passed straight to Resend as its ``bcc`` /
    ``cc`` lists; blanks are dropped and an empty list leaves the field out."""
    try:
        email = (to or "").strip()
        if not email:
            reason = "skipped: missing recipient email"
            _log(reason)
            return {"ok": False, "skipped": True, "reason": reason}

        resolved = resolve_api_key(account_name=account_name)
        if resolved[0] is None:
            reason = resolved[1]
            _log(reason)
            return {"ok": False, "skipped": True, "reason": reason}

        account_label, api_key = resolved
        # Subjects must be single-line — never let a caller/user value inject
        # a newline into an email header.
        safe_subject = re.sub(r"[\r\n]+", " ", subject or "").strip()
        payload: dict[str, Any] = {
            "from": sender(),
            "to": [email],
            "subject": safe_subject,
            "html": html,
            "text": text if text is not None else "",
        }
        rt = reply_to()
        if rt:
            payload["reply_to"] = rt
        bcc_list = [str(b).strip() for b in (bcc or []) if str(b or "").strip()]
        if bcc_list:
            payload["bcc"] = bcc_list
        cc_list = [str(c).strip() for c in (cc or []) if str(c or "").strip()]
        if cc_list:
            payload["cc"] = cc_list

        send_fn = _SENDER if _SENDER is not None else _default_http_send
        result = send_fn(api_key, payload)
        msg_id = ""
        if isinstance(result, dict):
            msg_id = str(result.get("id") or "")
        _log(f"sent: id={msg_id} account={account_label} to={email}")
        return {"ok": True, "id": msg_id, "account": account_label}
    except Exception as exc:
        reason = f"send failed: {exc}"
        _log(reason)
        return {"ok": False, "error": str(exc), "reason": reason}


# ---------------------------------------------------------------------------
# Templates (pure — no I/O)
# ---------------------------------------------------------------------------


def _safe_display_name(user: dict | None) -> str:
    raw = ""
    if isinstance(user, dict):
        raw = user.get("display_name") or ""
    # Collapse newlines/CRs so a display name can never split a Subject header.
    cleaned = re.sub(r"[\r\n]+", " ", str(raw)).strip()
    return cleaned


def _greeting_name(user: dict | None) -> str:
    name = _safe_display_name(user)
    if name:
        return name
    if isinstance(user, dict):
        email = (user.get("email") or "").strip()
        if email and "@" in email:
            return email.split("@", 1)[0]
    return "there"


# Brand tokens — match website/app/globals.css (light default).
_FONT_DISPLAY = (
    "'Iowan Old Style', 'Palatino Linotype', Palatino, Georgia, serif"
)
_FONT_BODY = (
    "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'Helvetica Neue', "
    "Helvetica, Arial, sans-serif"
)
_DOWNLOAD_URL = "https://doitaanya.com/download"
_APPROVED_CTA_LABEL = "download for macOS"


def _wrap_html(title: str, body_html: str) -> str:
    # quote=False so apostrophes stay literal (&#x27; would violate the
    # no-semicolon copy rule once style attrs are stripped for checks).
    safe_title = html_lib.escape(title, quote=False)
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{safe_title}</title></head>"
        '<body style="margin:0;padding:0;background:#f5f2ea;'
        f"font-family:{_FONT_BODY};"
        'color:#1b1812;">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'border="0" style="background:#f5f2ea;padding:32px 16px;">'
        '<tr><td align="center">'
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'border="0" style="max-width:520px;background:#fbf9f4;border-radius:14px;'
        "border:1px solid rgba(27,24,18,0.09);padding:36px 28px;text-align:left;\">"
        f'<tr><td style="font-family:{_FONT_DISPLAY};font-size:26px;font-weight:400;'
        'letter-spacing:-0.02em;color:#1b1812;padding-bottom:24px;">aanya</td></tr>'
        f'<tr><td style="font-family:{_FONT_BODY};font-size:15px;line-height:1.6;'
        f'color:#55503f;">{body_html}</td></tr>'
        '<tr><td style="padding-top:32px;font-size:13px;line-height:1.5;color:#8a8474;">'
        '<a href="https://doitaanya.com/" style="color:#8a8474;text-decoration:underline;">'
        "doitaanya.com</a></td></tr>"
        "</table></td></tr></table></body></html>"
    )


def _cta_button(url: str, label: str) -> str:
    """Inline-styled, table-based CTA for email-client compatibility."""
    safe_url = html_lib.escape(url, quote=True)
    safe_label = html_lib.escape(label, quote=False)
    return (
        '<table role="presentation" cellspacing="0" cellpadding="0" border="0" '
        'style="margin:24px 0 8px 0;"><tr>'
        '<td align="left" style="border-radius:8px;background:#a8641f;">'
        f'<a href="{safe_url}" style="display:inline-block;padding:14px 24px;'
        f"font-family:{_FONT_BODY};font-size:15px;font-weight:600;line-height:1.2;"
        'color:#fff8ee;text-decoration:none;border-radius:8px;">'
        f"{safe_label}</a>"
        "</td></tr></table>"
    )


def _p(inner: str) -> str:
    return (
        f'<p style="margin:0 0 16px 0;font-family:{_FONT_BODY};'
        f'font-size:15px;line-height:1.6;color:#55503f;">{inner}</p>'
    )


def _signoff() -> str:
    return (
        f'<p style="margin:24px 0 0 0;font-family:{_FONT_BODY};'
        'font-size:15px;line-height:1.6;color:#55503f;">aanya</p>'
    )


def _render_signup_received(user: dict) -> tuple[str, str, str]:
    name = _greeting_name(user)
    name_html = html_lib.escape(name, quote=False)
    subject = "we've got your invitation"
    body = (
        _p(f"hi {name_html},")
        + _p(
            "got your invitation request. aanya is invite-only, so there's "
            "nothing you need to do. we'll be in touch once it's approved."
        )
        + _signoff()
    )
    text = (
        f"hi {name},\n\n"
        "got your invitation request. aanya is invite-only, so there's "
        "nothing you need to do. we'll be in touch once it's approved.\n\n"
        "aanya\n\nhttps://doitaanya.com/"
    )
    return subject, _wrap_html(subject, body), text


def _render_approved(user: dict) -> tuple[str, str, str]:
    name = _greeting_name(user)
    name_html = html_lib.escape(name, quote=False)
    subject = "you're in"
    url = _DOWNLOAD_URL
    body = (
        _p(f"hi {name_html},")
        + _p(
            "you're approved. grab the macOS app at the link below. "
            "that page always points at the current release."
        )
        + _cta_button(url, _APPROVED_CTA_LABEL)
        + _p(
            f'<a href="{html_lib.escape(url, quote=True)}" '
            f'style="color:#a8641f;text-decoration:underline;word-break:break-all;">'
            f"{html_lib.escape(url, quote=False)}</a>"
        )
        + _p(
            "sign in with the same email address and password you signed up with."
        )
        + _signoff()
    )
    text = (
        f"hi {name},\n\n"
        "you're approved. grab the macOS app at the link below. "
        "that page always points at the current release.\n\n"
        f"{_APPROVED_CTA_LABEL}: {url}\n\n"
        "sign in with the same email address and password you signed up with.\n\n"
        "aanya\n\nhttps://doitaanya.com/"
    )
    return subject, _wrap_html(subject, body), text


def _render_welcome(user: dict) -> tuple[str, str, str]:
    """Sent the moment someone signs up: their account is ready to use."""
    name = _greeting_name(user)
    name_html = html_lib.escape(name, quote=False)
    subject = "welcome to aanya"
    url = _DOWNLOAD_URL
    body = (
        _p(f"hi {name_html},")
        + _p(
            "your account is ready. download aanya for your computer at the "
            "link below. that page always has the current release."
        )
        + _cta_button(url, "download aanya")
        + _p(
            f'<a href="{html_lib.escape(url, quote=True)}" '
            f'style="color:#a8641f;text-decoration:underline;word-break:break-all;">'
            f"{html_lib.escape(url, quote=False)}</a>"
        )
        + _p("sign in with the email address and password you just signed up with.")
        + _signoff()
    )
    text = (
        f"hi {name},\n\n"
        "your account is ready. download aanya for your computer at the link "
        "below. that page always has the current release.\n\n"
        f"download aanya: {url}\n\n"
        "sign in with the email address and password you just signed up with.\n\n"
        "aanya\n\nhttps://doitaanya.com/"
    )
    return subject, _wrap_html(subject, body), text


def _render_signup_admin(user: dict) -> tuple[str, str, str]:
    """Tell the operator someone signed up (no action needed)."""
    name = str(user.get("display_name") or "").strip() or "someone"
    email = _user_email(user)
    subject = f"new sign-up: {name}"
    rows = [("name", name), ("email", email)]
    table = "".join(
        f'<tr><td style="padding:6px 16px 6px 0;color:#8a8474;font-size:14px;">{k}</td>'
        f'<td style="padding:6px 0;color:#1b1812;font-size:15px;">{html_lib.escape(v, quote=False)}</td></tr>'
        for k, v in rows
    )
    body = (
        _p("someone just signed up. their account is already active.")
        + f'<table role="presentation" cellspacing="0" cellpadding="0" border="0">{table}</table>'
    )
    text = "someone just signed up. their account is already active.\n\n" + "\n".join(f"{k}: {v}" for k, v in rows)
    return subject, _wrap_html(subject, body), text


def send_welcome(user: dict, account_name: str | None = None) -> dict:
    email = _user_email(user)
    if not email:
        reason = "skipped: missing recipient email"
        _log(reason)
        return {"ok": False, "skipped": True, "reason": reason}
    subject, html, text = _render_welcome(user if isinstance(user, dict) else {})
    return send_email(email, subject, html, text=text, account_name=account_name)


def send_signup_admin(user: dict, account_name: str | None = None) -> dict:
    to = (os.environ.get("AANYA_ONBOARDING_NOTIFY_TO") or os.environ.get("AANYA_WAITLIST_NOTIFY_TO")
          or "owner@example.com").strip()
    subject, html, text = _render_signup_admin(user if isinstance(user, dict) else {})
    return send_email(to, subject, html, text=text, account_name=account_name)


def _render_declined(user: dict) -> tuple[str, str, str]:
    name = _greeting_name(user)
    name_html = html_lib.escape(name, quote=False)
    subject = "about your invitation"
    body = (
        _p(f"hi {name_html},")
        + _p("we weren't able to approve your invitation this time.")
        + _p(
            "if you think that's a mistake, reply to this email and "
            "we'll take another look."
        )
        + _signoff()
    )
    text = (
        f"hi {name},\n\n"
        "we weren't able to approve your invitation this time.\n\n"
        "if you think that's a mistake, reply to this email and "
        "we'll take another look.\n\n"
        "aanya\n\nhttps://doitaanya.com/"
    )
    return subject, _wrap_html(subject, body), text


def _render_password_reset(user: dict, url: str) -> tuple[str, str, str]:
    name = _greeting_name(user)
    name_html = html_lib.escape(name, quote=False)
    safe_url = html_lib.escape(url, quote=True)
    subject = "reset your aanya password"
    body = (
        _p(f"hi {name_html},")
        + _p(
            "someone asked to reset the password for your aanya account. "
            "if that was you, use the button below to choose a new one."
        )
        + _cta_button(url, "set a new password")
        + _p(
            f'<a href="{safe_url}" '
            f'style="color:#a8641f;text-decoration:underline;word-break:break-all;">'
            f"{html_lib.escape(url, quote=False)}</a>"
        )
        + _p(
            "the link works once and expires in one hour. if you didn't ask for "
            "this, you can ignore this email and your password stays the same."
        )
        + _signoff()
    )
    text = (
        f"hi {name},\n\n"
        "someone asked to reset the password for your aanya account. "
        "if that was you, open the link below to choose a new one.\n\n"
        f"{url}\n\n"
        "the link works once and expires in one hour. if you didn't ask for "
        "this, you can ignore this email and your password stays the same.\n\n"
        "aanya\n\nhttps://doitaanya.com/"
    )
    return subject, _wrap_html(subject, body), text


def _render_password_set(user: dict, welcome: bool) -> tuple[str, str, str]:
    """Sent right after a password is set through a link. For somebody who has
    just been invited it also carries the download page. For a reset it is the
    notice that the password changed, so a stranger's reset can't go unseen."""
    name = _greeting_name(user)
    name_html = html_lib.escape(name, quote=False)
    email = _user_email(user)
    email_html = html_lib.escape(email, quote=False)
    url = _DOWNLOAD_URL
    safe_url = html_lib.escape(url, quote=True)
    if welcome:
        subject = "your aanya password is set"
        body = (
            _p(f"hi {name_html},")
            + _p(
                f"your password is set. sign in to aanya with {email_html} "
                "and the password you chose."
            )
            + _p("if you haven't installed it yet, the download page has the steps:")
            + _cta_button(url, "download aanya")
            + _p(
                f'<a href="{safe_url}" '
                f'style="color:#a8641f;text-decoration:underline;word-break:break-all;">'
                f"{html_lib.escape(url, quote=False)}</a>"
            )
            + _p("if you didn't set this password yourself, reply to this email right away.")
            + _signoff()
        )
        text = (
            f"hi {name},\n\n"
            f"your password is set. sign in to aanya with {email} "
            "and the password you chose.\n\n"
            "if you haven't installed it yet, the download page has the steps:\n"
            f"{url}\n\n"
            "if you didn't set this password yourself, reply to this email right away.\n\n"
            "aanya\n\nhttps://doitaanya.com/"
        )
    else:
        subject = "your aanya password was changed"
        body = (
            _p(f"hi {name_html},")
            + _p(
                "the password for your aanya account was just changed, and every "
                "device was signed out. sign in again with the new password."
            )
            + _p("if this wasn't you, reply to this email right away.")
            + _signoff()
        )
        text = (
            f"hi {name},\n\n"
            "the password for your aanya account was just changed, and every "
            "device was signed out. sign in again with the new password.\n\n"
            "if this wasn't you, reply to this email right away.\n\n"
            "aanya\n\nhttps://doitaanya.com/"
        )
    return subject, _wrap_html(subject, body), text


_EARLY_ACCESS_OS = {
    "mac": (
        "Mac",
        "https://doitaanya.com/download#mac",
        "macOS shows a warning at first because the app isn't signed with Apple yet. "
        "It's expected and only happens once.",
    ),
    # For someone who ticked more than one system: the page picks theirs.
    "any": (
        "Mac or Windows",
        "https://doitaanya.com/download",
        "On a Mac, macOS shows a warning at first because the app isn't signed with "
        "Apple yet. On Windows you may see \"Windows protected your PC\", so choose "
        "More info, then Run anyway. Both are expected and only happen once.",
    ),
    "windows": (
        "Windows",
        "https://doitaanya.com/download#windows",
        "Windows may say \"Windows protected your PC\", because the installer isn't "
        "signed yet. It's expected. Choose More info, then Run anyway.",
    ),
}


def _render_early_access(user: dict, set_url: str, platform: str) -> tuple[str, str, str]:
    """A personal invitation: early access, a link to choose a password (the
    account already exists), and the download page for their system."""
    label, download_url, warning = _EARLY_ACCESS_OS.get(platform, _EARLY_ACCESS_OS["mac"])
    # First name only: "Hi Ricardo", not "Hi Ricardo Carapeto".
    name = (_greeting_name(user).split() or ["there"])[0]
    name_html = html_lib.escape(name, quote=False)
    email = _user_email(user)
    email_html = html_lib.escape(email, quote=False)
    safe_set = html_lib.escape(set_url, quote=True)
    safe_dl = html_lib.escape(download_url, quote=True)
    subject = "You're in: set your password and download aanya"

    def link(url: str, safe: str) -> str:
        return _p(
            f'<a href="{safe}" style="color:#a8641f;text-decoration:underline;'
            f'word-break:break-all;">{html_lib.escape(url, quote=False)}</a>'
        )

    body = (
        _p(f"Hi {name_html},")
        + _p(
            "You joined the aanya waitlist, and I'm opening early access to a small "
            "first group. You're in, and I've already created your account."
        )
        + _p("<strong>Step 1. Set your password.</strong>")
        + _cta_button(set_url, "Set my password")
        + link(set_url, safe_set)
        + _p(
            f"It works once and expires in 48 hours. Your account uses this email "
            f"address, {email_html}."
        )
        + _p(f"<strong>Step 2. Download aanya for {label}.</strong>")
        + _cta_button(download_url, "Download aanya")
        + link(download_url, safe_dl)
        + _p(
            "Please follow the steps on that page for opening the app the first "
            f"time. {html_lib.escape(warning, quote=False)}"
        )
        + _p("Then sign in with your email and the password you set.")
        + _p(
            "It's early, so things may be rough in places. If anything breaks or "
            "confuses you, reply to this email and tell me."
        )
        + _p("Thanks for being one of the first,<br>Harsh")
    )
    text = (
        f"Hi {name},\n\n"
        "You joined the aanya waitlist, and I'm opening early access to a small "
        "first group. You're in, and I've already created your account.\n\n"
        "Step 1. Set your password.\n"
        f"{set_url}\n"
        f"It works once and expires in 48 hours. Your account uses this email "
        f"address, {email}.\n\n"
        f"Step 2. Download aanya for {label}.\n"
        f"{download_url}\n"
        "Please follow the steps on that page for opening the app the first "
        f"time. {warning}\n\n"
        "Then sign in with your email and the password you set.\n\n"
        "It's early, so things may be rough in places. If anything breaks or "
        "confuses you, reply to this email and tell me.\n\n"
        "Thanks for being one of the first,\nHarsh"
    )
    return subject, _wrap_html(subject, body), text


def _render_password_set_admin(user: dict, welcome: bool = False) -> tuple[str, str, str]:
    """Tell the operator that somebody set or reset their password."""
    email = _user_email(user)
    name = _safe_display_name(user) or email or "someone"
    name_clean = re.sub(r"[\r\n]+", " ", name).strip()
    if welcome:
        subject = f"{name_clean} set their password"
        detail = (
            f"{name_clean} ({email}) just set their password from the invitation, "
            "so they opened the email and are getting started."
        )
    else:
        subject = f"{name_clean} reset their password"
        detail = (
            f"{name_clean} ({email}) just reset their password using the "
            "forgot password link. every device they were signed in on was signed out."
        )
    body = (
        _p(html_lib.escape(detail, quote=False))
        + _cta_button("https://doitaanya.com/admin/", "see the accounts")
    )
    text = f"{detail}\n\nhttps://doitaanya.com/admin/"
    return subject, _wrap_html(subject, body), text


def _render_download_link(user: dict) -> tuple[str, str, str]:
    name = _greeting_name(user)
    name_html = html_lib.escape(name, quote=False)
    subject = "your aanya download"
    url = _DOWNLOAD_URL
    body = (
        _p(f"hi {name_html},")
        + _p("here's the desktop download:")
        + _p(
            f'<a href="{html_lib.escape(url, quote=True)}" '
            f'style="color:#a8641f;text-decoration:underline;word-break:break-all;">'
            f"{html_lib.escape(url, quote=False)}</a>"
        )
        + _p("that page always points at the current release.")
        + _signoff()
    )
    text = (
        f"hi {name},\n\n"
        "here's the desktop download:\n"
        f"{url}\n\n"
        "that page always points at the current release.\n\n"
        "aanya\n\nhttps://doitaanya.com/"
    )
    return subject, _wrap_html(subject, body), text


def _clean_version(version: str) -> str:
    """Single-line, stripped version string — safe for a Subject header."""
    return re.sub(r"[\r\n]+", " ", str(version or "")).strip()


_RELEASES_BASE = "https://aanya-releases-014490262341.s3.ap-south-1.amazonaws.com/desktop"
# One installer per system. These addresses always serve the newest release
# (the release workflow re-uploads each one), so a link in an old mail still
# gives the current app. Order is the order the buttons appear in.
_INSTALLERS = (
    ("mac", "download for macOS", f"{_RELEASES_BASE}/aanya-desktop-latest-arm64.dmg"),
    ("windows", "download for Windows", f"{_RELEASES_BASE}/aanya-desktop-latest-x64-setup.exe"),
    ("linux", "download for Linux", f"{_RELEASES_BASE}/aanya-desktop-latest-x86_64.AppImage"),
)
_PLATFORM_KEYS = {
    "darwin": "mac", "mac": "mac", "macos": "mac",
    "win32": "windows", "windows": "windows", "win": "windows",
    "linux": "linux",
}
_MAX_NOTES = 6
_RELEASE_NOTES_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "website", "data", "release-notes.json",
)


def _platform_keys(platforms) -> list[str]:
    """What a device reported (darwin, win32, linux) as mac / windows / linux,
    in button order, without repeats. Unknown values are dropped."""
    seen = {_PLATFORM_KEYS.get(str(x or "").strip().lower()) for x in (platforms or [])}
    return [key for key, _label, _url in _INSTALLERS if key in seen]


def _installers_for(platforms) -> list[tuple[str, str]]:
    """(label, url) for each system this person uses, or all three when we
    do not know which one they are on."""
    keys = _platform_keys(platforms)
    return [(label, url) for key, label, url in _INSTALLERS if not keys or key in keys]


def _tidy_note(note: str) -> str:
    """One release note as a line of mail copy: one line, no semicolon or
    long dash (the mail's own copy rules), no trailing full stop."""
    t = re.sub(r"\s+", " ", str(note or "")).strip()
    t = t.replace(" — ", ", ").replace("—", ", ").replace(";", ",")
    return t.rstrip(".").strip()


def release_notes_for(version: str, path: str | None = None) -> list[str]:
    """What is new in ``version``, from website/data/release-notes.json (the
    same list the download page and the in-app walkthrough use). Empty when
    the version has no entry or the file cannot be read."""
    try:
        with open(path or _RELEASE_NOTES_PATH, encoding="utf-8") as fh:
            entry = (json.load(fh).get("versions") or {}).get(_clean_version(version)) or {}
        notes = [_tidy_note(n) for n in (entry.get("notes") or [])]
    except Exception:  # noqa: BLE001 - the mail still goes out without the list
        return []
    return [n for n in notes if n]


def _render_new_version(
    version: str,
    url: str,
    user: dict | None = None,
    notes: list[str] | None = None,
    platforms=None,
) -> tuple[str, str, str]:
    """Subject/html/text for a new desktop release.

    ``notes`` is what changed (read from the release notes when omitted),
    ``platforms`` is which systems this person uses aanya on (taken from
    ``user["platforms"]`` when omitted). With no known system the mail offers
    all three installers. ``url`` is kept for callers that pass it and is no
    longer shown: each button goes straight to that system's installer."""
    name = _greeting_name(user)
    name_html = html_lib.escape(name, quote=False)
    v = _clean_version(version)
    v_html = html_lib.escape(v, quote=False)
    subject = f"aanya {v} is out"
    if notes is None:
        notes = release_notes_for(v)
    notes = [_tidy_note(n) for n in (notes or []) if _tidy_note(n)]
    shown, more = notes[:_MAX_NOTES], max(0, len(notes) - _MAX_NOTES)
    if platforms is None and isinstance(user, dict):
        platforms = user.get("platforms")
    installers = _installers_for(platforms)

    intro = f"there's a new version of the aanya desktop app: {v_html}."
    update = (
        "already have the app? you don't need to download anything. open aanya "
        "and it will offer the update, or choose Check for Updates in the menu, "
        "then restart to install."
    )
    fresh = (
        "setting it up on a new computer? get the installer here."
        if len(installers) == 1
        else "setting it up on a new computer? pick the installer for it."
    )

    body = _p(f"hi {name_html},") + _p(intro)
    if shown:
        items = "".join(
            f'<li style="margin:0 0 8px 0;">{html_lib.escape(n, quote=False)}</li>' for n in shown
        )
        body += _p("what's new:") + (
            f'<ul style="margin:0 0 16px 0;padding:0 0 0 20px;font-family:{_FONT_BODY};'
            f'font-size:15px;line-height:1.6;color:#55503f;">{items}</ul>'
        )
        if more:
            body += _p(f"and {more} more.")
    body += _p(update) + _p(fresh)
    for label, link in installers:
        body += _cta_button(link, label)

    text = f"hi {name},\n\nthere's a new version of the aanya desktop app: {v}.\n\n"
    if shown:
        text += "what's new:\n" + "".join(f"- {n}\n" for n in shown)
        text += (f"and {more} more.\n" if more else "") + "\n"
    text += update + "\n\n" + fresh + "\n\n"
    text += "".join(f"{label}: {link}\n" for label, link in installers)
    text += "\naanya\n\nhttps://doitaanya.com/"
    return subject, _wrap_html(subject, body), text


def _user_email(user: dict | str | None) -> str:
    if isinstance(user, str):
        return user.strip()
    if isinstance(user, dict):
        return (user.get("email") or "").strip()
    return ""


def _as_user_dict(user_or_email: dict | str | None) -> dict:
    if isinstance(user_or_email, dict):
        return user_or_email
    if isinstance(user_or_email, str):
        return {"email": user_or_email.strip(), "display_name": ""}
    return {}


def send_signup_received(user: dict, account_name: str | None = None) -> dict:
    email = _user_email(user)
    if not email:
        reason = "skipped: missing recipient email"
        _log(reason)
        return {"ok": False, "skipped": True, "reason": reason}
    subject, html, text = _render_signup_received(user if isinstance(user, dict) else {})
    return send_email(email, subject, html, text=text, account_name=account_name)


def send_approved(user: dict, account_name: str | None = None) -> dict:
    email = _user_email(user)
    if not email:
        reason = "skipped: missing recipient email"
        _log(reason)
        return {"ok": False, "skipped": True, "reason": reason}
    subject, html, text = _render_approved(user if isinstance(user, dict) else {})
    return send_email(email, subject, html, text=text, account_name=account_name)


def send_declined(user: dict, account_name: str | None = None) -> dict:
    email = _user_email(user)
    if not email:
        reason = "skipped: missing recipient email"
        _log(reason)
        return {"ok": False, "skipped": True, "reason": reason}
    subject, html, text = _render_declined(user if isinstance(user, dict) else {})
    return send_email(email, subject, html, text=text, account_name=account_name)


def send_password_reset(user: dict, url: str, account_name: str | None = None) -> dict:
    email = _user_email(user)
    if not email:
        reason = "skipped: missing recipient email"
        _log(reason)
        return {"ok": False, "skipped": True, "reason": reason}
    subject, html, text = _render_password_reset(user if isinstance(user, dict) else {}, url)
    return send_email(email, subject, html, text=text, account_name=account_name)


def send_password_set(user: dict, welcome: bool = False, account_name: str | None = None) -> dict:
    email = _user_email(user)
    if not email:
        reason = "skipped: missing recipient email"
        _log(reason)
        return {"ok": False, "skipped": True, "reason": reason}
    subject, html, text = _render_password_set(user if isinstance(user, dict) else {}, welcome)
    return send_email(email, subject, html, text=text, account_name=account_name)


def send_early_access(user: dict, set_url: str, platform: str = "mac",
                      to: str | None = None, bcc: list[str] | None = None,
                      account_name: str | None = None) -> dict:
    """Send the personal early-access invitation. ``to`` overrides the
    recipient (used to send a preview to the operator first)."""
    target = (to or _user_email(user) or "").strip()
    if not target:
        reason = "skipped: missing recipient email"
        _log(reason)
        return {"ok": False, "skipped": True, "reason": reason}
    subject, html, text = _render_early_access(user if isinstance(user, dict) else {}, set_url, platform)
    return send_email(target, subject, html, text=text, account_name=account_name, bcc=bcc)


def send_password_set_admin(user: dict, to: str, welcome: bool = False,
                            account_name: str | None = None) -> dict:
    """Tell the operator somebody set or reset their password. Never raises."""
    subject, html, text = _render_password_set_admin(user if isinstance(user, dict) else {}, welcome)
    return send_email(to, subject, html, text=text, account_name=account_name)


def send_download_link(
    user_or_email: dict | str,
    account_name: str | None = None,
) -> dict:
    user = _as_user_dict(user_or_email)
    email = _user_email(user)
    if not email:
        reason = "skipped: missing recipient email"
        _log(reason)
        return {"ok": False, "skipped": True, "reason": reason}
    subject, html, text = _render_download_link(user)
    return send_email(email, subject, html, text=text, account_name=account_name)


def send_new_version(
    user: dict | str,
    version: str,
    account_name: str | None = None,
) -> dict:
    """Tell one user a new desktop version is out. Never raises."""
    user_dict = _as_user_dict(user)
    email = _user_email(user_dict)
    if not email:
        reason = "skipped: missing recipient email"
        _log(reason)
        return {"ok": False, "skipped": True, "reason": reason}
    subject, html, text = _render_new_version(version, _DOWNLOAD_URL, user_dict)
    return send_email(email, subject, html, text=text, account_name=account_name)


_OS_LABELS = {"mac": "macOS", "windows": "Windows", "linux": "Linux"}


def _os_phrase(systems) -> str:
    names = [_OS_LABELS.get(str(x), str(x)) for x in (systems or [])]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def _render_waitlist_joined(entry: dict) -> tuple[str, str, str]:
    name = _greeting_name({"display_name": entry.get("name"), "email": entry.get("email")})
    name_html = html_lib.escape(name, quote=False)
    systems = _os_phrase(entry.get("os"))
    subject = "you're on the aanya waitlist"
    founding = ""
    if entry.get("founding"):
        pos = entry.get("position")
        spot = f"you're number {pos} on the list, so you're" if pos else "you're"
        founding = (
            f"{spot} one of our first {entry.get('founding_limit') or 100} founding members. when aanya is released, "
            "you get your first month free and 30% off for life."
        )
        subject = "you're on the aanya waitlist, as a founding member"
    on_line = (
        f"you're on the list, and we noted that you use {systems}."
        if systems else "you're on the list."
    )
    body = (
        _p(f"hi {name_html},")
        + _p(html_lib.escape(on_line, quote=False))
        + _p(
            "aanya is a personal assistant that lives on your computer. she talks with you, "
            "learns how you work by watching you do it once, keeps an eye on the things you "
            "care about, and gets the work done in your apps."
        )
        + (_p(html_lib.escape(founding, quote=False)) if founding else "")
        + _p(
            "we're letting people in a few at a time. we'll write to you at this address "
            "as soon as she's ready for you. there's nothing else you need to do."
        )
        + _signoff()
    )
    text = (
        f"hi {name},\n\n{on_line}\n\n"
        "aanya is a personal assistant that lives on your computer. she talks with you, "
        "learns how you work by watching you do it once, keeps an eye on the things you "
        "care about, and gets the work done in your apps.\n\n"
        + (f"{founding}\n\n" if founding else "")
        + "we're letting people in a few at a time. we'll write to you at this address "
        "as soon as she's ready for you. there's nothing else you need to do.\n\n"
        "aanya\n\nhttps://doitaanya.com/"
    )
    return subject, _wrap_html(subject, body), text


def _render_waitlist_admin(entry: dict, total: int | None = None) -> tuple[str, str, str]:
    name = re.sub(r"[\r\n]+", " ", str(entry.get("name") or "")).strip() or "(no name)"
    email = str(entry.get("email") or "").strip()
    systems = _os_phrase(entry.get("os")) or "not given"
    subject = f"new on the waitlist: {name}"
    rows = [("name", name), ("email", email), ("uses", systems)]
    if entry.get("position"):
        place = f"#{entry['position']}" + (" (founding member)" if entry.get("founding") else "")
        rows.append(("place", place))
    if total:
        rows.append(("people on the list", str(total)))
    table = "".join(
        f'<tr><td style="padding:6px 16px 6px 0;color:#8a8474;font-size:14px;">{k}</td>'
        f'<td style="padding:6px 0;color:#1b1812;font-size:15px;">{html_lib.escape(v, quote=False)}</td></tr>'
        for k, v in rows
    )
    body = (
        _p("someone just joined the waitlist.")
        + f'<table role="presentation" cellspacing="0" cellpadding="0" border="0">{table}</table>'
        + _cta_button("https://doitaanya.com/admin/waitlist/", "see the waitlist")
    )
    text = "someone just joined the waitlist.\n\n" + "\n".join(f"{k}: {v}" for k, v in rows)
    return subject, _wrap_html(subject, body), text


def send_waitlist_joined(entry: dict, account_name: str | None = None) -> dict:
    """Thank-you note to the person who joined. Never raises."""
    subject, html, text = _render_waitlist_joined(entry)
    return send_email(str(entry.get("email") or ""), subject, html, text=text, account_name=account_name)


def send_waitlist_admin(entry: dict, to: str, total: int | None = None,
                        account_name: str | None = None) -> dict:
    """Tell the operator someone joined. Never raises."""
    subject, html, text = _render_waitlist_admin(entry, total)
    return send_email(to, subject, html, text=text, account_name=account_name)


# ---------------------------------------------------------------------------
# Event dispatch
# ---------------------------------------------------------------------------


def _handler_signup_pending(*, user: dict, account_name: str | None = None, **_kw) -> dict:
    return send_signup_received(user, account_name=account_name)


def _handler_signup_auto_approved(*, user: dict, account_name: str | None = None, **_kw) -> dict:
    result = send_welcome(user, account_name=account_name)
    try:
        send_signup_admin(user, account_name=account_name)
    except Exception:
        pass
    return result


def _handler_approved(*, user: dict, account_name: str | None = None, **_kw) -> dict:
    return send_approved(user, account_name=account_name)


def _handler_password_reset_requested(*, user: dict, url: str,
                                      account_name: str | None = None, **_kw) -> dict:
    return send_password_reset(user, url, account_name=account_name)


def _handler_password_set(*, user: dict, welcome: bool = False,
                          account_name: str | None = None, **_kw) -> dict:
    return send_password_set(user, welcome=welcome, account_name=account_name)


def _handler_password_set_admin(*, user: dict, to: str, welcome: bool = False,
                                account_name: str | None = None, **_kw) -> dict:
    return send_password_set_admin(user, to, welcome=welcome, account_name=account_name)


def _handler_declined(*, user: dict, account_name: str | None = None, **_kw) -> dict:
    return send_declined(user, account_name=account_name)


def _handler_download(*, user: dict | None = None, email: str | None = None,
                      account_name: str | None = None, **_kw) -> dict:
    target: dict | str | None = user if user is not None else email
    if target is None:
        reason = "skipped: missing recipient email"
        _log(reason)
        return {"ok": False, "skipped": True, "reason": reason}
    return send_download_link(target, account_name=account_name)


def _handler_version_released(*, user: dict, version: str,
                              account_name: str | None = None, **_kw) -> dict:
    return send_new_version(user, version, account_name=account_name)


EVENTS: dict[str, Callable[..., dict]] = {
    "user.signup_pending": _handler_signup_pending,
    "user.signup_auto_approved": _handler_signup_auto_approved,
    "user.approved": _handler_approved,
    "user.declined": _handler_declined,
    "user.password_reset_requested": _handler_password_reset_requested,
    "user.password_set": _handler_password_set,
    "admin.password_set": _handler_password_set_admin,
    "desktop.download_requested": _handler_download,
    "desktop.version_released": _handler_version_released,
}


def emit(event: str, sync: bool = False, **kwargs) -> dict | None:
    """Look up ``event`` in ``EVENTS`` and run its handler.

    Default (``sync=False``) runs in a daemon thread so an HTTP request never
    blocks on Resend. ``sync=True`` is the test path — runs inline and
    returns the handler's result dict. Unknown event → warn, return None.
    The async path wraps everything so a thread can never raise into the
    caller.
    """
    handler = EVENTS.get(event)
    if handler is None:
        _log(f"unknown event: {event}")
        return None

    if sync:
        try:
            return handler(**kwargs)
        except Exception as exc:
            reason = f"emit({event}) failed: {exc}"
            _log(reason)
            return {"ok": False, "error": str(exc), "reason": reason}

    def _run() -> None:
        try:
            handler(**kwargs)
        except Exception as exc:
            _log(f"emit({event}) failed: {exc}")

    t = threading.Thread(target=_run, name=f"notify-{event}", daemon=True)
    t.start()
    return None

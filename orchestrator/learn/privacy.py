"""Privacy filter for learn-mode event logs.

The Mac recorder already refuses to write text typed into a secure field. This
is the second line of defence, applied on the brain before anything is stored
or sent to a model, so a bug or an older recorder cannot leak a password:

  * any typed run marked secure, or typed into a field whose role/label says
    password / passcode / PIN / OTP / CVV / card number, becomes "<redacted>"
    with its length
  * a typed run that looks like a one-time code or a secret (a short all-digit
    run, a long unbroken high-entropy token) becomes "<redacted>" too
  * element values on secure fields are dropped
  * clipboard events, if any ever appear, are dropped entirely
  * redact.redact() strips labelled keys, bearer tokens and similar from every
    remaining string
"""
from __future__ import annotations

import math
import re
from collections import Counter

from ..memory import redact as _redact

REDACTED = "<redacted>"

_SECRET_FIELD_RE = re.compile(
    r"pass(word|code|phrase)?|\bpin\b|otp|one[- ]?time|verification code|security code|"
    r"\bcvv\b|\bcvc\b|card number|ssn|secret|2fa|mfa|auth(entication)? code",
    re.I,
)
_OTP_RE = re.compile(r"^\s*\d{4,8}\s*$")
_DROP_TYPES = {"clipboard", "paste_content"}


def _entropy(s: str) -> float:
    if not s:
        return 0.0
    counts = Counter(s)
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def looks_secret(text: str) -> bool:
    """A typed run that is probably a code or credential even though the field
    was not marked secure."""
    t = (text or "").strip()
    if not t:
        return False
    if _OTP_RE.match(t):
        return True
    # One unbroken token, long, mixed classes, high entropy: an API key / password.
    if " " not in t and len(t) >= 12:
        classes = sum(bool(re.search(p, t)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
        if classes >= 3 and _entropy(t) >= 3.3:
            return True
    return False


def _field_is_secret(field: dict | None) -> bool:
    if not isinstance(field, dict):
        return False
    if field.get("secure") or "Secure" in str(field.get("role", "")) or "Secure" in str(field.get("subrole", "")):
        return True
    blob = " ".join(str(field.get(k, "")) for k in ("title", "label", "placeholder", "help"))
    return bool(_SECRET_FIELD_RE.search(blob))


def _scrub_element(el: dict | None) -> dict:
    if not isinstance(el, dict):
        return {}
    out = {k: v for k, v in el.items() if k in ("role", "subrole", "title", "label", "help", "placeholder", "value", "url", "secure")}
    if _field_is_secret(out):
        out.pop("value", None)
    for k, v in list(out.items()):
        if isinstance(v, str):
            out[k] = _redact.redact(v)[:200]
    return out


def scrub_event(ev: dict) -> dict | None:
    """The safe version of one event, or None to drop it."""
    if not isinstance(ev, dict) or ev.get("type") in _DROP_TYPES:
        return None
    e = dict(ev)
    if e.get("type") == "typed":
        field = e.get("field") if isinstance(e.get("field"), dict) else {}
        text = str(e.get("text") or "")
        secret = bool(e.get("secure")) or _field_is_secret(field) or looks_secret(text) or text == REDACTED
        if secret:
            e["text"] = REDACTED
            e["length"] = int(e.get("length") or 0) if text == REDACTED else len(text)
            e["secure"] = True
        else:
            e["text"] = _redact.redact(text)[:500]
        e["field"] = _scrub_element(field)
    elif e.get("type") == "click":
        e["element"] = _scrub_element(e.get("element"))
    for k in ("title", "url", "name"):
        if isinstance(e.get(k), str):
            e[k] = _redact.redact(e[k])[:500]
    return e


def scrub_events(events: list[dict]) -> list[dict]:
    out = []
    for ev in events or []:
        s = scrub_event(ev)
        if s is not None:
            out.append(s)
    return out

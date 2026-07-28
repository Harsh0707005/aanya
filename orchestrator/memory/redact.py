"""Strip secrets and volatile values before anything is stored in long-term
memory or fed to the consolidation LLM.

Two separate jobs, both required by the learning system:

1. SECRETS. Tool arguments and results now get persisted (the `actions` table)
   and sent to an extraction model. Those payloads routinely contain API
   tokens, presigned URLs, private keys, and passwords. `redact()` blanks them
   so they never reach the database or a model prompt.

2. VOLATILE VALUES. aanya should learn PROCEDURES and IDENTITIES ("to run a
   command on an instance, use SendCommand then poll ListCommandInvocations";
   "the app lives at /opt/aanya"), never LIVE STATE (a token, an IP, whether
   something is currently running). Live state goes stale instantly and, if
   remembered, gets confidently reported as fact — exactly how a rotated API
   token would be handed back as "the" token. `looks_volatile()` flags a
   candidate fact as unsafe to store so callers can drop it.

Best-effort by design: this is a filter, not a guarantee. It cannot catch every
shape of secret, so it is a layer of defence, not a licence to be careless
about what gets logged in the first place.
"""

import re

_PLACEHOLDER = "[redacted]"

# key=value / "key": "value" shapes where the KEY names something sensitive.
_SENSITIVE_KEY = (
    r"(?:api[_-]?key|secret|password|passwd|token|bearer|credential|"
    r"access[_-]?key|private[_-]?key|client[_-]?secret|auth)"
)

_PATTERNS: list[tuple[re.Pattern, str]] = [
    # key=VALUE  /  key: VALUE  /  "key": "VALUE"
    (re.compile(rf'(["\']?{_SENSITIVE_KEY}["\']?\s*[:=]\s*["\']?)([^\s,"\'}}\)]+)', re.I),
     rf"\1{_PLACEHOLDER}"),
    # Authorization: Bearer <jwt-ish>
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{12,}", re.I), rf"\1{_PLACEHOLDER}"),
    # AWS access key ids are a fixed, recognisable shape
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{12,}\b"), _PLACEHOLDER),
    # Presigned-URL signatures and similar query-string credentials
    (re.compile(r"([?&](?:X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token|sig|signature)=)[^&\s]+", re.I),
     rf"\1{_PLACEHOLDER}"),
    # PEM blocks
    (re.compile(r"-----BEGIN[^-]+PRIVATE KEY-----.*?-----END[^-]+PRIVATE KEY-----", re.S),
     _PLACEHOLDER),
    # ssh public/private key material
    (re.compile(r"\bssh-(?:rsa|ed25519|dss)\s+[A-Za-z0-9+/=]{20,}"), _PLACEHOLDER),
]

# A long, high-entropy run with no spaces — the shape of a raw token that was
# printed without any labelling key. Deliberately conservative (40+ chars, mixed
# classes) so ordinary identifiers, paths, and hashes-in-context survive.
_BARE_SECRET = re.compile(r"\b(?=[A-Za-z0-9_\-]{40,}\b)(?=[^\s]*[A-Za-z])(?=[^\s]*\d)[A-Za-z0-9_\-]{40,}\b")


def redact(text: str | None) -> str:
    """Return `text` with anything that looks like a secret replaced."""
    if not text:
        return ""
    out = str(text)
    for pattern, replacement in _PATTERNS:
        out = pattern.sub(replacement, out)
    return _BARE_SECRET.sub(_PLACEHOLDER, out)


# Values that are true only right now. A fact mentioning one of these should not
# be written to long-term memory — it must be re-fetched live instead.
_VOLATILE_HINTS = (
    "token", "secret", "password", "api key", "api_key", "credential",
    "ip address", "public ip", "elastic ip", "ip is",
    "currently running", "currently stopped", "is running", "is stopped",
    "is active", "is down", "is up right now", "status is",
    "commandid", "command id", "session id", "request id",
    "unread", "right now", "at the moment", "as of today",
)

_IPV4 = re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")


def looks_volatile(text: str | None) -> bool:
    """True if this candidate fact is live/ephemeral state rather than durable
    knowledge — a token, an address, or a right-now status. Callers should skip
    storing it and re-fetch instead.

    Deliberately errs toward NOT learning: a missing memory costs one tool call,
    while a stale one gets confidently reported as current fact.
    """
    if not text:
        return False
    lowered = str(text).lower()
    if any(hint in lowered for hint in _VOLATILE_HINTS):
        return True
    return bool(_IPV4.search(lowered))

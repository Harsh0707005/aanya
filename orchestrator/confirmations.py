"""Ask the person before anything outward or irreversible.

One rule, enforced in the tool registry (not left to the prompt): a tool call
that would SEND something to someone else, PUBLISH publicly, PAY / trade /
transfer, or DELETE external data is held the first time it is attempted,
with a message telling the model to say plainly what it is about to do and
ask. The call can only go through after the person has replied — a new
user-facing turn — so an outward action can never complete inside the same
autonomous turn that decided on it.

Two tiers:

* HARD (pay, delete, publish): always held until the person says yes.
* SOFT (send, write): skipped when the person's own request for this run
  already asked for it ("send Leo the sample", "reply to her", "post the
  update") — re-asking would be nagging. Held when the request didn't ask
  (a worker told to "handle her inbox" that decides to reply).

After the person replies to a hold, actions of that kind may run for
``APPROVAL_WINDOW_S`` (so "send it to all three" doesn't nag three times).
A reply that is clearly a no ("don't", "cancel", "stop", "not yet") clears
the hold instead. State is in-process; ``AANYA_CONFIRM_ACTIONS=0`` disables
the gate entirely (owner's call, emergencies).

Not covered on purpose (documented gaps): desktop_control driving a native
app, and run_shell/terminal — those already have their own destructive-
command guard, and a shell is too free-form to classify.
"""

from __future__ import annotations

import contextvars
import os
import re
import threading
import time
from urllib.parse import urlparse

HARD = frozenset({"pay", "delete", "publish"})
SOFT = frozenset({"send", "write"})

APPROVAL_WINDOW_S = 300.0   # after the person replies, that kind may run this long
ASK_TTL_S = 1800.0          # a hold nobody answered is forgotten after this

_request: contextvars.ContextVar[str | None] = contextvars.ContextVar("confirm_request", default=None)
_lock = threading.Lock()
_asked: dict[tuple[str, str], float] = {}          # (uid, kind) -> when we asked
_turns: dict[str, tuple[float, bool]] = {}         # uid -> (last user turn, said no)

# What the person's own words authorise, per soft kind.
_AUTHORIZES = {
    "send": re.compile(
        r"\b(send|sends|sent|email|e-mail|mail|message|msg|text|dm|reply|replies|respond|"
        r"forward|notify|ping|tell\s+\w+\s+(that|about)|let\s+\w+\s+know|share\s+(it|this|that)\s+with)\b",
        re.IGNORECASE,
    ),
    "write": re.compile(
        r"\b(post|submit|create|update|change|apply|upload|register|sign\s*up|book|order|"
        r"add\s+(it|this|that|them)\s+to|put\s+(it|this|that)\s+(in|on))\b",
        re.IGNORECASE,
    ),
}
_NEGATIVE = re.compile(
    r"^\s*(no|nope|don'?t|do not|cancel|stop|wait|hold( on| off)?|not yet|never ?mind|abort|skip it)\b",
    re.IGNORECASE,
)

# Composio tool slugs: APP_VERB_OBJECT. Reads are never gated.
_READ = re.compile(r"^(GET|LIST|FETCH|SEARCH|FIND|READ|RETRIEVE|LOOKUP|CHECK|COUNT|DOWNLOAD)\b|_(GET|LIST|FETCH|SEARCH|FIND|READ|RETRIEVE)_", re.IGNORECASE)
_SLUG_KINDS = (
    ("pay", re.compile(r"(PAY|PAYMENT|REFUND|TRANSFER|CHARGE|PURCHASE|CHECKOUT|PLACE_ORDER|CREATE_ORDER|SUBMIT_ORDER|BUY|SELL)", re.IGNORECASE)),
    ("delete", re.compile(r"(DELETE|REMOVE|DESTROY|TRASH|PERMANENTLY|PURGE|WIPE)", re.IGNORECASE)),
    ("publish", re.compile(r"(PUBLISH|CREATE_TWEET|POST_TWEET|CREATE_POST|PUBLISH_POST|TWEET|POST_STATUS|SHARE_POST|CREATE_PAGE_POST)", re.IGNORECASE)),
    ("send", re.compile(r"(SEND|REPLY|CREATE_MESSAGE|POST_MESSAGE|CHAT_POST|SEND_MESSAGE|SEND_EMAIL|SEND_MAIL|INVITE|NOTIFY)", re.IGNORECASE)),
)


def enabled() -> bool:
    return os.environ.get("AANYA_CONFIRM_ACTIONS", "1").strip().lower() not in {"0", "false", "no", "off"}


# ------------------------------------------------------------- classification


def _app_name(slug: str) -> str:
    return (slug.split("_", 1)[0] or "an app").replace("GOOGLE", "Google").title()


def _slug_kind(slug: str) -> tuple[str, str] | None:
    s = (slug or "").strip().upper()
    if not s or _READ.search(s):
        return None
    for kind, rx in _SLUG_KINDS:
        if rx.search(s):
            verb = {"pay": "make a payment or place an order", "delete": "delete something",
                    "publish": "post something publicly", "send": "send a message"}[kind]
            return kind, f"{verb} through {_app_name(s)}"
    return None


def _composio(args: dict) -> tuple[str, str] | None:
    found: tuple[str, str] | None = None
    for item in (args or {}).get("tools") or []:
        if not isinstance(item, dict):
            continue
        hit = _slug_kind(str(item.get("tool_slug") or ""))
        if hit is None:
            continue
        # The most serious kind in the batch decides.
        if found is None or _rank(hit[0]) > _rank(found[0]):
            found = hit
    return found


def _rank(kind: str) -> int:
    return {"pay": 4, "delete": 3, "publish": 2, "send": 1, "write": 0}.get(kind, 0)


def _host(url: str) -> str:
    try:
        return urlparse(str(url or "")).netloc or "that site"
    except Exception:
        return "that site"


def classify(tool: str, args: dict) -> tuple[str, str] | None:
    """(kind, plain description of what would happen) or None if the call is
    read-only / internal / already guarded elsewhere."""
    args = args or {}
    if tool == "composio_multi_execute_tool":
        return _composio(args)
    if tool == "web_api_call":
        method = str(args.get("method") or "GET").strip().upper()
        if method == "DELETE":
            return "delete", f"delete something on {_host(args.get('url'))}"
        if method in {"POST", "PUT", "PATCH"}:
            return "write", f"make a change on {_host(args.get('url'))} ({method})"
        return None
    if tool == "zerodha_integration":
        action = str(args.get("action") or "")
        if action in {"place_order", "modify_order", "cancel_order", "mf_place_order", "mf_cancel_order"}:
            return "pay", f"{action.replace('_', ' ')} on your Zerodha account"
        return None
    if tool == "aws_integration":
        action = str(args.get("action") or "")
        if "terminate" in action or action.startswith(("delete", "ec2_delete")):
            return "delete", f"{action.replace('_', ' ')} in AWS (not recoverable)"
        return None
    if tool == "godaddy_dns":
        action = str(args.get("action") or "")
        if action.startswith("delete") or action.startswith("replace"):
            return "delete", f"{action.replace('_', ' ')} on your domain's DNS"
        return None
    return None


# ------------------------------------------------------------- run context


def set_request(text: str | None) -> contextvars.Token:
    """Called by core.run: the request this run is carrying out (the person's
    own words, or for a worker its brief)."""
    return _request.set(text)


def current_request() -> str | None:
    """The request the current run is carrying out, if any."""
    return _request.get()


def reset_request(token: contextvars.Token) -> None:
    try:
        _request.reset(token)
    except ValueError:
        _request.set(None)


def note_user_turn(uid, text: str) -> None:
    """Called by core.run for a user-facing turn: the person just spoke. A
    clear 'no' clears any pending hold for them instead of approving it."""
    key = str(uid)
    negative = bool(_NEGATIVE.match(text or ""))
    with _lock:
        _turns[key] = (time.time(), negative)
        if negative:
            for k in [k for k in _asked if k[0] == key]:
                _asked.pop(k, None)


# ------------------------------------------------------------- the gate


# A request to DRAFT something is not permission to send it, even though it
# usually names the recipient and says "reply" ("draft a reply to Leo").
_DRAFT_ONLY = re.compile(r"\bdraft(s|ed|ing)?\b", re.IGNORECASE)


def _authorized_by_request(kind: str) -> bool:
    rx = _AUTHORIZES.get(kind)
    text = _request.get() or ""
    if not (rx and text and rx.search(text)):
        return False
    if kind == "send" and _DRAFT_ONLY.search(text):
        return False
    return True


def _approved(uid: str, kind: str, now: float) -> bool:
    asked_at = _asked.get((uid, kind))
    if asked_at is None:
        return False
    if now - asked_at > ASK_TTL_S:
        _asked.pop((uid, kind), None)
        return False
    turn = _turns.get(uid)
    if turn is None:
        return False
    turn_at, negative = turn
    return (not negative) and turn_at > asked_at and (now - turn_at) <= APPROVAL_WINDOW_S


# ------------------------------------------------------------- read-only runs
#
# A run she starts on her own (initiative.py) may look into the person's
# connected apps but must never change anything there. For such a run the
# test is strict: an app action runs only when its name says it reads, and
# says nothing about writing. Anything unclear is refused.

_read_only: contextvars.ContextVar[bool] = contextvars.ContextVar("aanya_read_only_run", default=False)
_READ_WORDS = frozenset({"GET", "LIST", "FETCH", "SEARCH", "FIND", "READ", "RETRIEVE", "LOOKUP", "CHECK",
                         "COUNT", "QUERY", "VIEW", "SHOW", "DESCRIBE", "EXPORT", "DOWNLOAD"})
_WRITE_WORDS = frozenset({"CREATE", "UPDATE", "DELETE", "REMOVE", "SEND", "REPLY", "POST", "PATCH", "PUT",
                          "ADD", "INSERT", "MODIFY", "EDIT", "WRITE", "MOVE", "TRASH", "ARCHIVE", "MARK",
                          "SET", "PUBLISH", "INVITE", "SHARE", "UPLOAD", "CANCEL", "ACCEPT", "DECLINE",
                          "FORWARD", "DRAFT", "MERGE", "CLOSE", "OPEN", "ASSIGN", "APPROVE", "REJECT",
                          "PAY", "BUY", "SELL", "TRANSFER", "REFUND", "CHARGE", "SUBMIT", "RUN", "EXECUTE",
                          "START", "STOP", "RESTART", "DEPLOY", "TRIGGER", "IMPORT", "COPY", "RENAME",
                          "STAR", "PIN", "MUTE", "BLOCK", "FOLLOW", "LIKE", "REACT", "SUBSCRIBE",
                          "UNSUBSCRIBE", "ENABLE", "DISABLE", "REVOKE", "GRANT", "EMPTY", "CLEAR", "PURGE",
                          "WIPE", "DESTROY", "BATCH", "MODIFYING", "TWEET", "COMMENT", "BOOK", "SCHEDULE"})


def set_read_only(on: bool = True) -> contextvars.Token:
    return _read_only.set(bool(on))


def reset_read_only(token: contextvars.Token) -> None:
    try:
        _read_only.reset(token)
    except Exception:
        pass


def reads_only(slug: str) -> bool:
    """True when an app action's name says it only reads."""
    words = set(str(slug or "").upper().split("_"))
    return bool(words & _READ_WORDS) and not (words & _WRITE_WORDS)


def _read_only_refusal(tool: str, args: dict) -> tuple[str, str] | None:
    if tool == "composio_multi_execute_tool":
        blocked = [str(i.get("tool_slug") or "?") for i in (args or {}).get("tools") or []
                   if isinstance(i, dict) and not reads_only(str(i.get("tool_slug") or ""))]
        if not blocked:
            return None
        what = ", ".join(blocked[:4])
    elif classify(tool, args) is not None:
        what = tool
    else:
        return None
    return (
        f"refused: nobody asked for this, so you may only READ from the person's apps here ({what} "
        "is not a read). Leave things as they are; if something needs doing, say so in your report "
        "and they can ask for it.",
        "change something in an app during a look-only run",
    )


def check(tool: str, args: dict) -> tuple[str, str] | None:
    """None to proceed, or (hold_message, description) when the call must
    first be put to the person."""
    if _read_only.get():
        refusal = _read_only_refusal(tool, args or {})
        if refusal is not None:
            return refusal
    if not enabled():
        return None
    hit = classify(tool, args)
    if hit is None:
        return None
    kind, description = hit
    if kind in SOFT and _authorized_by_request(kind):
        return None
    from . import user_scope

    uid = str(user_scope.effective_user_id())
    now = time.time()
    with _lock:
        if _approved(uid, kind, now):
            return None
        _asked[(uid, kind)] = now
    msg = (
        f"hold: this would {description}. It needs the person's go-ahead first — tell them, in one "
        "plain sentence, exactly what you are about to do and ask. Only after they say yes, call this "
        "again with the same arguments. Do not change the arguments or try another route to get around this."
    )
    return msg, description


def _reset_for_tests() -> None:
    with _lock:
        _asked.clear()
        _turns.clear()

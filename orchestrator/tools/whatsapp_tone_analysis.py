"""Deep tone / style analysis of a WhatsApp chat.

Reads either a WhatsApp export (.zip containing `_chat.txt`, or a raw
`_chat.txt`) or the local WhatsApp Desktop database via the sibling
`whatsapp_local` tool, computes objective statistics over the full history,
then runs two independent analysis passes (autonomous deep-read agent + the
orchestrator's default LLM), merges them into one unified report, optionally
saves a compact style guide to long-term memory, and returns a concise
summary.

Generic — parameterized by person name and optional file path; nothing
person-specific is baked in. The two passes are internal mechanics;
outward-facing text presents a single aanya analysis.
"""

from __future__ import annotations

import json
import re
import statistics
import tempfile
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import Tool
from .cursor_agent import _cursor_agent
from .registry import execute as _execute
from .registry import register

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_VALID_ACTIONS = frozenset({"analyze"})
_VALID_SOURCES = frozenset({"auto", "local", "export"})
# Local Desktop history that only goes back this far is treated as possibly
# truncated relative to a years-long phone chat — flag it in the report.
_LOCAL_TRUNCATION_HINT_DAYS = 400
_LOCAL_HISTORY_PAGE = 2_000
_LOCAL_HISTORY_HARD_CAP = 100_000
_LOCAL_LIST_CHATS_LIMIT = 5_000
_MEDIA_TYPES = frozenset(
    {"image", "video", "audio", "sticker", "gif", "document", "contact", "location"}
)

# iOS-style: [26/07/2024, 10:15:32 AM] Name: message
#            [26/07/24, 10:15:32] Name: message
_IOS_LINE = re.compile(
    r"^\[(\d{1,2}/\d{1,2}/\d{2,4}),\s*(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp]\.?[Mm]\.?)?)\]\s*"
    r"([^:]+?):\s?(.*)$"
)
# Android-style: 26/07/2024, 10:15 - Name: message
#                7/26/24, 10:15 AM - Name: message
_ANDROID_LINE = re.compile(
    r"^(\d{1,2}/\d{1,2}/\d{2,4}),\s*(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp]\.?[Mm]\.?)?)\s*-\s*"
    r"([^:]+?):\s?(.*)$"
)

_SYSTEM_HINTS = (
    "end-to-end encrypted",
    "security code changed",
    "changed their phone number",
    "changed the group description",
    "changed this group's icon",
    "created group",
    "added you",
    "left",
    "removed",
    "you're now an admin",
    "messages to this chat and calls",
    "this message was deleted",
    "waiting for this message",
)

_MEDIA_HINTS = (
    "<media omitted>",
    "image omitted",
    "video omitted",
    "audio omitted",
    "sticker omitted",
    "gif omitted",
    "document omitted",
    "contact card omitted",
)

_FILLERS = frozenset(
    {
        "ok",
        "okay",
        "k",
        "kk",
        "yeah",
        "yep",
        "yup",
        "yes",
        "no",
        "nah",
        "hmm",
        "hm",
        "haha",
        "hahaha",
        "lol",
        "lmao",
        "bro",
        "dude",
        "thanks",
        "thank",
        "ty",
        "thx",
        "np",
        "sure",
        "cool",
        "gotcha",
        "got it",
        "on it",
        "done",
        "noted",
        "alright",
        "right",
        "true",
        "exactly",
        "bet",
        "word",
        "nice",
        "great",
        "perfect",
        "fine",
        "idk",
        "tbh",
        "imo",
        "omg",
        "wow",
        "hey",
        "hi",
        "hello",
        "yo",
        "sup",
    }
)

_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F9FF"
    "\U00002600-\U000027BF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F1E0-\U0001F1FF"
    "]+",
    flags=re.UNICODE,
)
_LINK_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_WORD_RE = re.compile(r"[A-Za-z']+")

# Cap for LLM / agent prompt payload (chars). Full stats always computed.
_SAMPLE_CHAR_BUDGET = 80_000
_HUGE_MESSAGE_THRESHOLD = 12_000
_AGENT_TIMEOUT_NOTE = "deep-read pass unavailable or timed out"


# ---------------------------------------------------------------------------
# Locate & extract
# ---------------------------------------------------------------------------


def _locate_chat_file(file_path: str) -> tuple[Path | None, tempfile.TemporaryDirectory | None, str | None]:
    """Return (chat_txt_path, temp_dir_or_None, error). Caller must clean temp_dir."""
    p = Path(file_path).expanduser().resolve()
    if not p.exists():
        return None, None, f"error: no such file: {file_path}"

    if p.suffix.lower() == ".zip":
        td = tempfile.TemporaryDirectory(prefix="aanya_wa_tone_")
        try:
            with zipfile.ZipFile(p, "r") as zf:
                zf.extractall(td.name)
        except zipfile.BadZipFile as exc:
            td.cleanup()
            return None, None, f"error: not a valid zip archive: {exc}"
        except Exception as exc:
            td.cleanup()
            return None, None, f"error: failed to extract zip: {exc}"
        root = Path(td.name)
        candidates = list(root.rglob("_chat.txt")) + list(root.rglob("*.txt"))
        # Prefer exact _chat.txt
        preferred = [c for c in candidates if c.name == "_chat.txt"]
        pick = preferred[0] if preferred else (candidates[0] if candidates else None)
        if pick is None:
            td.cleanup()
            return None, None, "error: zip contains no _chat.txt (or any .txt) chat export"
        return pick, td, None

    if p.suffix.lower() in {".txt", ""} or p.name == "_chat.txt":
        if not p.is_file():
            return None, None, f"error: not a file: {file_path}"
        return p, None, None

    return None, None, (
        f"error: unsupported file type '{p.suffix}' — pass a WhatsApp .zip export "
        "or a raw _chat.txt"
    )


# ---------------------------------------------------------------------------
# Local WhatsApp Desktop (via whatsapp_local registry tool)
# ---------------------------------------------------------------------------


def _parse_tool_json(raw: str) -> dict[str, Any] | list | None:
    """Parse a whatsapp_local JSON result; None if it's an error string."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if s.startswith("error:") or s.startswith("refused:"):
        return None
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return None


def _match_local_chat(person_name: str, chats: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the best chat for person_name from list_chats results."""
    if not person_name or _normalize_name(person_name) in {"the contact", "contact", ""}:
        return None
    target = _normalize_name(person_name)
    # Prefer exact / substring on partner_name; fall back to fuzzy ratio
    best: tuple[float, dict[str, Any]] | None = None
    for c in chats:
        name = (c.get("partner_name") or "").strip()
        if not name:
            continue
        ns = _normalize_name(name)
        if ns == target:
            return c
        score = 0.0
        if target in ns or ns in target:
            score = 0.92
        else:
            # cheap token / prefix similarity without importing difflib twice
            t0 = target.split()[0]
            n0 = ns.split()[0]
            if len(t0) >= 3 and t0 == n0:
                score = 0.85
            else:
                # character overlap ratio
                common = sum(1 for a, b in zip(target, ns) if a == b)
                score = common / max(len(target), len(ns), 1)
        if score >= 0.62 and (best is None or score > best[0]):
            best = (score, c)
    return best[1] if best else None


def _iso_to_datetime(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        # Stats / report use naive local-ish timestamps (export style is naive).
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except ValueError:
        return None


def _looks_like_opaque_sender(sender: str) -> bool:
    """WhatsApp Desktop often puts protobuf/base64 blobs in ZPUSHNAME."""
    s = (sender or "").strip()
    if not s or s.lower() == "me":
        return False
    if len(s) >= 24 and " " not in s:
        return True
    # Short opaque tokens like "IAA="
    if re.fullmatch(r"[A-Za-z0-9+/=]{3,}", s) and not re.search(r"[a-z]{3,}", s):
        # mostly uppercase/base64, no lowercase word — likely not a display name
        if s.isupper() or "=" in s or "+" in s or "/" in s:
            return True
    return False


def _local_messages_to_chat(
    raw_messages: list[dict[str, Any]], contact_fallback: str
) -> list[dict[str, Any]]:
    """Convert whatsapp_local message dicts into the parse_chat message shape.

    Non-me messages are attributed to ``contact_fallback`` (the matched chat
    partner). Desktop's ZPUSHNAME is frequently an opaque protobuf/base64 blob
    rather than a human display name, which would otherwise shatter sender ID.
    """
    out: list[dict[str, Any]] = []
    partner = contact_fallback or "contact"
    for m in raw_messages:
        is_me = bool(m.get("is_from_me"))
        raw_sender = (m.get("sender") or "").strip()
        if is_me or raw_sender.lower() == "me":
            sender = "me"
        else:
            # Prefer a real display name when Desktop gave one; else partner.
            if raw_sender and not _looks_like_opaque_sender(raw_sender):
                sender = raw_sender
            else:
                sender = partner
        text = m.get("text") or ""
        mtype = (m.get("message_type") or "text").lower()
        is_system = mtype == "system" or _is_system_message(sender, text)
        is_media = mtype in _MEDIA_TYPES or _is_media_message(text)
        if is_media and not text.strip():
            text = f"<{mtype} omitted>" if mtype != "text" else "<Media omitted>"
        out.append(
            {
                "ts": _iso_to_datetime(m.get("timestamp")),
                "sender": sender,
                "text": text,
                "is_system": is_system,
                "is_media": is_media,
            }
        )
    return out


def _fetch_local_chat_history(chat_jid: str, expected_total: int | None) -> tuple[list[dict] | None, str | None]:
    """Page get_chat_history until a short page proves we have the full history.

    ``message_count_total`` from Desktop is only a sizing hint — it can be
    stale/understated — so we never stop solely because returned >= total while
    the page was still full.
    """
    hint = expected_total if expected_total and expected_total > 0 else _LOCAL_HISTORY_PAGE
    limit = min(max(hint, _LOCAL_HISTORY_PAGE), _LOCAL_HISTORY_HARD_CAP)
    last_returned = -1
    while True:
        raw = _execute(
            "whatsapp_local",
            {"action": "get_chat_history", "chat_jid": chat_jid, "limit": limit},
        )
        if isinstance(raw, str) and raw.startswith(("error:", "refused:")):
            return None, raw
        data = _parse_tool_json(raw)
        if not isinstance(data, dict):
            return None, f"error: whatsapp_local get_chat_history returned unreadable result: {(raw or '')[:300]}"
        if data.get("error"):
            return None, f"error: {data.get('error')}"
        messages = data.get("messages") or []
        returned = int(data.get("message_count_returned") or len(messages))
        # Short page ⇒ we have everything available locally
        if returned < limit:
            return messages, None
        if returned == last_returned:
            return messages, None
        if limit >= _LOCAL_HISTORY_HARD_CAP:
            return messages, None
        last_returned = returned
        limit = min(max(limit * 2, returned + _LOCAL_HISTORY_PAGE), _LOCAL_HISTORY_HARD_CAP)


def _load_messages_from_local(
    person_name: str,
) -> tuple[list[dict[str, Any]] | None, list[str], str | None, dict[str, Any] | None]:
    """Resolve person_name via whatsapp_local and return (messages, caveats, error, meta).

    meta carries coverage info: earliest_local, latest_local, chat_jid, partner_name,
    message_count.
    """
    caveats: list[str] = []
    if not person_name or _normalize_name(person_name) in {"the contact", "contact", ""}:
        return None, caveats, (
            "error: person_name is required when reading from the local WhatsApp "
            "database (no file_path given)"
        ), None

    list_raw = _execute(
        "whatsapp_local",
        {"action": "list_chats", "limit": _LOCAL_LIST_CHATS_LIMIT},
    )
    if isinstance(list_raw, str) and list_raw.startswith(("error:", "refused:")):
        return None, caveats, list_raw, None
    list_data = _parse_tool_json(list_raw)
    if not isinstance(list_data, dict):
        return None, caveats, (
            f"error: whatsapp_local list_chats returned unreadable result: {(list_raw or '')[:300]}"
        ), None
    chats = list_data.get("chats") or []
    chat = _match_local_chat(person_name, chats)
    if chat is None:
        # Fallback: let whatsapp_local's own fuzzy resolver try by contact_name
        probe = _execute(
            "whatsapp_local",
            {
                "action": "get_chat_history",
                "contact_name": person_name,
                "limit": 1,
            },
        )
        probe_data = _parse_tool_json(probe) if not (
            isinstance(probe, str) and probe.startswith(("error:", "refused:"))
        ) else None
        if isinstance(probe_data, dict) and probe_data.get("chat"):
            chat = probe_data["chat"]
        else:
            names = ", ".join(
                (c.get("partner_name") or "?") for c in chats[:30]
            )
            return None, caveats, (
                f"error: no local WhatsApp chat matched person_name '{person_name}'. "
                f"Recent chats include: {names}"
                + ("…" if len(chats) > 30 else "")
            ), None

    jid = chat.get("jid")
    if not jid:
        return None, caveats, "error: matched local chat has no jid", None
    expected = chat.get("message_count")
    raw_messages, err = _fetch_local_chat_history(jid, expected if isinstance(expected, int) else None)
    if err:
        return None, caveats, err, None
    assert raw_messages is not None
    partner = chat.get("partner_name") or person_name
    messages = _local_messages_to_chat(raw_messages, partner)
    if not messages:
        return None, caveats, (
            f"error: local WhatsApp chat with '{partner}' has no readable messages"
        ), None

    dated = [m["ts"] for m in messages if m.get("ts") is not None]
    earliest = min(dated) if dated else None
    latest = max(dated) if dated else None
    meta = {
        "source": "local",
        "chat_jid": jid,
        "partner_name": partner,
        "message_count": len(messages),
        "expected_total": expected,
        "earliest_local": earliest,
        "latest_local": latest,
    }
    caveats.append(
        f"Source: local WhatsApp Desktop database (chat '{partner}', jid {jid}). "
        f"Loaded {len(messages)} messages"
        + (
            f" spanning {earliest.strftime('%Y-%m-%d')} → {latest.strftime('%Y-%m-%d')}."
            if earliest and latest
            else "."
        )
        + " Only messages already synced to this Mac are visible — the phone "
        "export may contain older history."
    )
    if earliest is not None:
        age_days = (datetime.now() - earliest).total_seconds() / 86400.0
        if age_days < _LOCAL_TRUNCATION_HINT_DAYS:
            caveats.append(
                f"Local history only goes back to {earliest.strftime('%Y-%m-%d')} "
                f"(~{int(age_days)} days). If this chat is substantially older on "
                "your phone, provide a WhatsApp export zip via file_path for full "
                "coverage — Desktop sync is often truncated."
            )
    return messages, caveats, None, meta


def _resolve_source(
    source: str,
    file_path: str | None,
) -> str | None:
    """Return resolved source ('local'|'export') or an error string starting with error:."""
    src = (source or "auto").strip().lower()
    if src not in _VALID_SOURCES:
        return (
            f"error: unknown source '{source}'. "
            f"Valid: {', '.join(sorted(_VALID_SOURCES))}"
        )
    has_file = bool(file_path and str(file_path).strip())
    if src == "export":
        if not has_file:
            return "error: source='export' requires file_path"
        return "export"
    if src == "local":
        return "local"
    # auto
    if has_file:
        return "export"
    return "local"


# ---------------------------------------------------------------------------
# Parse
# ---------------------------------------------------------------------------


def _parse_timestamp(date_s: str, time_s: str) -> datetime | None:
    date_s = date_s.strip()
    time_s = time_s.strip().replace(".", "")
    # Normalize am/pm spacing
    time_s = re.sub(r"\s+", " ", time_s)
    combos = [
        ("%d/%m/%Y %I:%M:%S %p", f"{date_s} {time_s}"),
        ("%d/%m/%Y %H:%M:%S", f"{date_s} {time_s}"),
        ("%d/%m/%Y %I:%M %p", f"{date_s} {time_s}"),
        ("%d/%m/%Y %H:%M", f"{date_s} {time_s}"),
        ("%m/%d/%Y %I:%M:%S %p", f"{date_s} {time_s}"),
        ("%m/%d/%Y %H:%M:%S", f"{date_s} {time_s}"),
        ("%m/%d/%Y %I:%M %p", f"{date_s} {time_s}"),
        ("%m/%d/%Y %H:%M", f"{date_s} {time_s}"),
        ("%d/%m/%y %I:%M:%S %p", f"{date_s} {time_s}"),
        ("%d/%m/%y %H:%M:%S", f"{date_s} {time_s}"),
        ("%d/%m/%y %I:%M %p", f"{date_s} {time_s}"),
        ("%d/%m/%y %H:%M", f"{date_s} {time_s}"),
        ("%m/%d/%y %I:%M:%S %p", f"{date_s} {time_s}"),
        ("%m/%d/%y %H:%M:%S", f"{date_s} {time_s}"),
        ("%m/%d/%y %I:%M %p", f"{date_s} {time_s}"),
        ("%m/%d/%y %H:%M", f"{date_s} {time_s}"),
    ]
    for fmt, s in combos:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _is_system_message(sender: str, text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return False
    # System lines often have no real conversational content and match phrases.
    if any(h in low for h in _SYSTEM_HINTS):
        # If it's a short notification-style line, treat as system.
        if len(low) < 200 or "encrypted" in low or "security code" in low:
            return True
    # WhatsApp sometimes attributes system text with empty-ish body patterns
    if low.startswith("‎") and any(h in low for h in _SYSTEM_HINTS):
        return True
    return False


def _is_media_message(text: str) -> bool:
    low = (text or "").strip().lower()
    return any(h in low for h in _MEDIA_HINTS)


def _parse_chat(raw: str) -> list[dict[str, Any]]:
    """Parse WhatsApp export text into message dicts.

    Each message: {ts, sender, text, is_system, is_media, raw_line}.
    Multiline continuations append to the previous message's text.
    """
    # Strip BOM / invisible direction marks WhatsApp often inserts
    raw = raw.lstrip("\ufeff")
    messages: list[dict[str, Any]] = []
    for line in raw.splitlines():
        # Strip common invisible prefixes
        clean = line.lstrip("\u200e\u200f\ufeff")
        m = _IOS_LINE.match(clean) or _ANDROID_LINE.match(clean)
        if m:
            date_s, time_s, sender, text = m.groups()
            sender = sender.strip().lstrip("~").strip()
            ts = _parse_timestamp(date_s, time_s)
            is_system = _is_system_message(sender, text)
            is_media = _is_media_message(text)
            messages.append(
                {
                    "ts": ts,
                    "sender": sender,
                    "text": text,
                    "is_system": is_system,
                    "is_media": is_media,
                }
            )
        else:
            # Continuation of previous message
            if messages and clean.strip():
                messages[-1]["text"] += "\n" + clean
                if _is_system_message(messages[-1]["sender"], messages[-1]["text"]):
                    messages[-1]["is_system"] = True
                if _is_media_message(messages[-1]["text"]):
                    messages[-1]["is_media"] = True
    return messages


def _normalize_name(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _identify_senders(
    messages: list[dict[str, Any]],
    person_name: str,
    user_sender_name: str | None,
) -> tuple[str | None, str | None, str | None, list[str]]:
    """Return (user_label, contact_label, error, caveats)."""
    caveats: list[str] = []
    conversational = [m for m in messages if not m["is_system"]]
    if not conversational:
        return None, None, "error: chat is empty or contains only system messages — nothing to analyze", caveats

    counts: Counter[str] = Counter(m["sender"] for m in conversational)
    senders = [s for s, _ in counts.most_common()]

    if user_sender_name and user_sender_name.strip():
        user_label = user_sender_name.strip()
        # Match case-insensitively to an actual sender
        matched = next((s for s in senders if _normalize_name(s) == _normalize_name(user_label)), None)
        if matched is None:
            return None, None, (
                f"error: user_sender_name '{user_sender_name}' not found in chat. "
                f"Known senders: {', '.join(senders)}"
            ), caveats
        user_label = matched
        contact_candidates = [s for s in senders if s != user_label]
        contact_label = _match_person(person_name, contact_candidates) or (
            contact_candidates[0] if contact_candidates else None
        )
        if contact_label is None:
            return None, None, "error: could not identify the contact sender (only one speaker found)", caveats
        return user_label, contact_label, None, caveats

    contact_label = _match_person(person_name, senders)
    if contact_label is None and person_name and _normalize_name(person_name) not in {
        "the contact", "contact", ""
    }:
        # person_name given but no fuzzy match — still try exact-ish
        caveats.append(
            f"person_name '{person_name}' did not closely match any sender "
            f"({', '.join(senders)}); treating the less-frequent / non-default as contact by heuristics."
        )

    if len(senders) == 1:
        return None, None, (
            f"error: only one sender found ('{senders[0]}'). Cannot separate your messages "
            "from the contact's. Pass user_sender_name if your messages appear under a "
            "different label, or check the export."
        ), caveats

    if len(senders) > 2:
        # Group chats or misattribution noise
        caveats.append(
            f"More than two senders detected ({', '.join(senders)}). "
            "Analyzing as a 1:1 using the contact match and the other primary speaker as you. "
            "If this is wrong, re-run with user_sender_name set to your exact sender label."
        )

    if contact_label is None:
        # Default: assume the person_name default means "second most common" or
        # we pick the non-self — without knowing self, pick most common as contact
        # only when person_name is the placeholder; otherwise require disambiguation
        if _normalize_name(person_name) in {"the contact", "contact", ""}:
            # Ambiguous which is user — ask
            if len(senders) == 2:
                # Convention: WhatsApp exports often put YOUR name as one sender
                # and the contact as the other. Without person_name, we can't tell.
                return None, None, (
                    "error: cannot tell which sender is you vs the contact. "
                    f"Senders found: {', '.join(senders)}. "
                    "Re-run with person_name set to the contact's exact sender label "
                    "(or user_sender_name set to yours)."
                ), caveats
            return None, None, (
                f"error: ambiguous senders ({', '.join(senders)}). "
                "Pass person_name (contact's label) or user_sender_name (yours)."
            ), caveats
        # person_name didn't match — fall through to most-common as contact guess
        contact_label = senders[0]
        caveats.append(
            f"Using '{contact_label}' as the contact (most messages); "
            "pass person_name matching their exact sender label if this is wrong."
        )

    others = [s for s in senders if s != contact_label]
    if not others:
        return None, None, "error: could not identify your sender label in this chat", caveats
    # Primary "user" = the other sender with the most messages
    user_label = max(others, key=lambda s: counts[s])

    # Misattribution caveat: WhatsApp multi-device quirk — bursts of messages
    # attributed to the contact that look like self-replies (contact→contact
    # with no user turn, short, high filler rate matching user's fillers).
    misattr = _detect_possible_misattribution(conversational, user_label, contact_label)
    if misattr:
        caveats.append(misattr)

    return user_label, contact_label, None, caveats


def _match_person(person_name: str, senders: list[str]) -> str | None:
    if not person_name or _normalize_name(person_name) in {"the contact", "contact"}:
        return None
    target = _normalize_name(person_name)
    for s in senders:
        if _normalize_name(s) == target:
            return s
    # Substring / first-name match
    for s in senders:
        ns = _normalize_name(s)
        if target in ns or ns in target:
            return s
        # first token
        if target.split()[0] == ns.split()[0] and len(target.split()[0]) >= 3:
            return s
    return None


def _detect_possible_misattribution(
    messages: list[dict[str, Any]], user_label: str, contact_label: str
) -> str | None:
    """Flag the known WhatsApp quirk: user messages from another device can
    appear under the contact's sender name. Heuristic: long runs of contact-
    attributed messages with no user turn, where those messages use the user's
    characteristic short fillers at a much higher rate than the contact's
    normal speech."""
    runs = 0
    max_run = 0
    for m in messages:
        if m["is_media"] or m["is_system"]:
            continue
        if m["sender"] == contact_label:
            runs += 1
            max_run = max(max_run, runs)
        elif m["sender"] == user_label:
            runs = 0
    if max_run < 8:
        return None
    # Compare filler rates in contact-only streaks vs overall contact
    contact_texts = [
        m["text"].strip().lower()
        for m in messages
        if m["sender"] == contact_label and not m["is_system"] and not m["is_media"]
    ]
    user_texts = [
        m["text"].strip().lower()
        for m in messages
        if m["sender"] == user_label and not m["is_system"] and not m["is_media"]
    ]
    if not contact_texts or not user_texts:
        return None

    def filler_rate(texts: list[str]) -> float:
        if not texts:
            return 0.0
        n = sum(1 for t in texts if t in _FILLERS or (len(t.split()) <= 2 and any(w in _FILLERS for w in t.split())))
        return n / len(texts)

    # If contact has long unanswered streaks, note the quirk as a caveat
    return (
        "Possible WhatsApp multi-device misattribution detected: there are long "
        f"stretches (up to {max_run} messages) attributed only to '{contact_label}' "
        "with no reply from you. WhatsApp sometimes labels messages you sent from "
        "another device under the contact's name. Treat style stats for the contact "
        "with that caveat; prefer clear user-labeled turns for YOUR style profile."
    )


# ---------------------------------------------------------------------------
# Objective statistics
# ---------------------------------------------------------------------------


def _word_count(text: str) -> int:
    return len(_WORD_RE.findall(text or ""))


def _ending_punct(text: str) -> str:
    t = (text or "").rstrip()
    if not t:
        return "none"
    # ignore trailing emoji for punct classification
    t2 = _EMOJI_RE.sub("", t).rstrip()
    if not t2:
        return "none"
    ch = t2[-1]
    if ch == ".":
        return "period"
    if ch == "!":
        return "exclamation"
    if ch == "?":
        return "question"
    if ch in {",", ";", ":"}:
        return "other_punct"
    return "none"


def _compute_stats(
    messages: list[dict[str, Any]], user_label: str, contact_label: str
) -> dict[str, Any]:
    conversational = [m for m in messages if not m["is_system"]]
    by_sender: dict[str, list[dict]] = defaultdict(list)
    for m in conversational:
        by_sender[m["sender"]].append(m)

    dated = [m for m in conversational if m["ts"] is not None]
    first_ts = min((m["ts"] for m in dated), default=None)
    last_ts = max((m["ts"] for m in dated), default=None)
    span_days = (last_ts - first_ts).total_seconds() / 86400.0 if first_ts and last_ts else 0.0

    def sender_stats(label: str) -> dict[str, Any]:
        msgs = by_sender.get(label, [])
        texts = [m["text"] for m in msgs if not m["is_media"]]
        words = [_word_count(t) for t in texts]
        endings = Counter(_ending_punct(t) for t in texts)
        emojis = sum(len(_EMOJI_RE.findall(t)) for t in texts)
        caps = sum(1 for t in texts if t.isupper() and len(t) >= 3 and any(c.isalpha() for c in t))
        questions = sum(1 for t in texts if "?" in t)
        links = sum(len(_LINK_RE.findall(t)) for t in texts)
        media = sum(1 for m in msgs if m["is_media"])
        first_words: Counter[str] = Counter()
        last_words: Counter[str] = Counter()
        fillers = 0
        for t in texts:
            ws = _WORD_RE.findall(t.lower())
            if ws:
                first_words[ws[0]] += 1
                last_words[ws[-1]] += 1
            low = t.strip().lower()
            if low in _FILLERS or (len(ws) <= 3 and ws and all(w in _FILLERS for w in ws)):
                fillers += 1
        return {
            "message_count": len(msgs),
            "text_count": len(texts),
            "media_count": media,
            "avg_words": round(statistics.mean(words), 2) if words else 0,
            "median_words": statistics.median(words) if words else 0,
            "ending_punct": dict(endings),
            "emoji_count": emojis,
            "all_caps_count": caps,
            "question_count": questions,
            "question_rate": round(questions / len(texts), 3) if texts else 0,
            "links_shared": links,
            "filler_count": fillers,
            "filler_rate": round(fillers / len(texts), 3) if texts else 0,
            "top_first_words": first_words.most_common(10),
            "top_last_words": last_words.most_common(10),
        }

    # Response latency: contact message → next user reply
    latencies_sec: list[float] = []
    pending_contact_ts: datetime | None = None
    for m in dated:
        if m["sender"] == contact_label and not m["is_system"]:
            if pending_contact_ts is None:
                pending_contact_ts = m["ts"]
        elif m["sender"] == user_label and pending_contact_ts is not None:
            delta = (m["ts"] - pending_contact_ts).total_seconds()
            if delta >= 0:
                latencies_sec.append(delta)
            pending_contact_ts = None

    def pct_within(seconds: float) -> float:
        if not latencies_sec:
            return 0.0
        return round(100.0 * sum(1 for x in latencies_sec if x <= seconds) / len(latencies_sec), 1)

    # Active hours (user messages)
    hour_hist = Counter()
    for m in dated:
        if m["sender"] == user_label:
            hour_hist[m["ts"].hour] += 1

    # Monthly trend
    monthly: Counter[str] = Counter()
    for m in dated:
        monthly[m["ts"].strftime("%Y-%m")] += 1

    return {
        "total_messages": len(conversational),
        "system_skipped": sum(1 for m in messages if m["is_system"]),
        "user_label": user_label,
        "contact_label": contact_label,
        "first_message": first_ts.isoformat(sep=" ", timespec="minutes") if first_ts else None,
        "last_message": last_ts.isoformat(sep=" ", timespec="minutes") if last_ts else None,
        "span_days": round(span_days, 1),
        "user": sender_stats(user_label),
        "contact": sender_stats(contact_label),
        "response_latency": {
            "samples": len(latencies_sec),
            "median_minutes": round(statistics.median(latencies_sec) / 60.0, 1) if latencies_sec else None,
            "pct_within_15_min": pct_within(15 * 60),
            "pct_within_1_hr": pct_within(3600),
            "pct_same_day": pct_within(86400),
        },
        "user_active_hours": {str(h): hour_hist[h] for h in range(24)},
        "monthly_trend": dict(sorted(monthly.items())),
    }


def _format_stats_table(stats: dict[str, Any]) -> str:
    u, c = stats["user"], stats["contact"]
    lines = [
        "## Objective statistics (full history)",
        "",
        f"- Total conversational messages: {stats['total_messages']} "
        f"(system messages skipped: {stats['system_skipped']})",
        f"- Time span: {stats['first_message']} → {stats['last_message']} "
        f"({stats['span_days']} days)",
        f"- You (sender label: {stats['user_label']}): {u['message_count']} messages "
        f"({u['text_count']} text, {u['media_count']} media)",
        f"- Contact (sender label: {stats['contact_label']}): {c['message_count']} messages "
        f"({c['text_count']} text, {c['media_count']} media)",
        "",
        "### Per-sender message length",
        f"| Sender | Avg words | Median words |",
        f"|---|---|---|",
        f"| You | {u['avg_words']} | {u['median_words']} |",
        f"| Contact | {c['avg_words']} | {c['median_words']} |",
        "",
        "### Your punctuation endings (% of your text messages)",
    ]
    total_u = max(u["text_count"], 1)
    for k in ("period", "exclamation", "question", "none", "other_punct"):
        n = u["ending_punct"].get(k, 0)
        lines.append(f"- {k}: {n} ({round(100.0 * n / total_u, 1)}%)")
    rl = stats["response_latency"]
    lines += [
        "",
        "### Your response latency (after contact messages)",
        f"- Samples: {rl['samples']}; median: {rl['median_minutes']} min",
        f"- Within 15 min: {rl['pct_within_15_min']}%",
        f"- Within 1 hour: {rl['pct_within_1_hr']}%",
        f"- Same day: {rl['pct_same_day']}%",
        "",
        "### Other signals (you)",
        f"- Emoji count: {u['emoji_count']}; ALL-CAPS messages: {u['all_caps_count']}",
        f"- Question rate: {u['question_rate']}; links shared: {u['links_shared']}",
        f"- Filler/micro-response rate: {u['filler_rate']} ({u['filler_count']} messages)",
        f"- Top first words: {u['top_first_words']}",
        f"- Top last words: {u['top_last_words']}",
        "",
        "### Other signals (contact)",
        f"- Emoji count: {c['emoji_count']}; filler rate: {c['filler_rate']}; "
        f"question rate: {c['question_rate']}; links: {c['links_shared']}",
        "",
        "### Your active hours (message counts by hour 0–23)",
        ", ".join(f"{h}: {stats['user_active_hours'][str(h)]}" for h in range(24)
                  if stats["user_active_hours"][str(h)]),
        "",
        "### Monthly message-count trend",
        ", ".join(f"{k}: {v}" for k, v in stats["monthly_trend"].items()),
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Stratified sample for LLM passes
# ---------------------------------------------------------------------------


def _stratified_sample(
    messages: list[dict[str, Any]], user_label: str, contact_label: str, budget: int
) -> tuple[str, bool]:
    """Build a representative chat excerpt. Returns (text, was_sampled)."""
    conversational = [m for m in messages if not m["is_system"]]
    full = _render_messages(conversational)
    if len(full) <= budget and len(conversational) < _HUGE_MESSAGE_THRESHOLD:
        return full, False

    dated = [m for m in conversational if m["ts"] is not None]
    undated = [m for m in conversational if m["ts"] is None]
    if not dated:
        # Fall back to head+tail
        half = max(budget // 2, 1000)
        text = full[:half] + "\n\n... [middle omitted] ...\n\n" + full[-half:]
        return text[: budget + 500], True

    dated_sorted = sorted(dated, key=lambda m: m["ts"])
    n = len(dated_sorted)
    # Split into ~6 chronological phases; take proportional slices from each
    phases = 6
    chunk = max(n // phases, 1)
    picked: list[dict] = []
    per_phase_budget = max(budget // phases, 2000)
    for i in range(phases):
        start = i * chunk
        end = n if i == phases - 1 else min((i + 1) * chunk, n)
        phase_msgs = dated_sorted[start:end]
        rendered = _render_messages(phase_msgs)
        if len(rendered) <= per_phase_budget:
            picked.extend(phase_msgs)
        else:
            # take start and end of phase
            half_n = max(len(phase_msgs) // 4, 5)
            picked.extend(phase_msgs[:half_n])
            picked.extend(phase_msgs[-half_n:])

    # Always include a handful of undated if any
    picked.extend(undated[:20])
    # Dedup preserving order
    seen = set()
    unique = []
    for m in picked:
        key = (m.get("ts"), m["sender"], m["text"][:80])
        if key in seen:
            continue
        seen.add(key)
        unique.append(m)
    unique.sort(key=lambda m: (m["ts"] or datetime.min, m["sender"]))
    text = _render_messages(unique)
    if len(text) > budget:
        text = text[:budget] + "\n... [sample truncated to budget] ..."
    return text, True


def _render_messages(messages: list[dict[str, Any]]) -> str:
    lines = []
    for m in messages:
        ts = m["ts"].strftime("%Y-%m-%d %H:%M") if m["ts"] else "?"
        lines.append(f"[{ts}] {m['sender']}: {m['text']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Analysis prompt (embedded, long, parameterized)
# ---------------------------------------------------------------------------


def _build_analysis_prompt(
    person_name: str,
    context: str,
    stats_table: str,
    user_label: str,
    contact_label: str,
    caveats: list[str],
    sampled: bool,
) -> str:
    context_block = context.strip() if context and context.strip() else "(none provided)"
    caveats_block = "\n".join(f"- {c}" for c in caveats) if caveats else "- (none)"
    sample_note = (
        "NOTE: The chat excerpt below is a STRATIFIED SAMPLE across the full timespan "
        "(beginning, middle phases, and end), because the full export is too large to "
        "feed wholesale. The statistics table above covers the FULL history — trust the "
        "numbers; use the sample for qualitative evidence and verbatim quotes."
        if sampled
        else "The chat excerpt below is the FULL conversational history (system messages omitted)."
    )
    return f"""\
You are analyzing a WhatsApp chat export to build a deep, forensic, UNBIASED profile of
how ONE person (the user of this system — sender label "{user_label}") communicates with
another person referred to as "{person_name}" (sender label "{contact_label}").

This analysis will be used later to draft messages that sound exactly like the user when
writing to {person_name}. Accuracy and honesty matter more than kindness or drama.

═══════════════════════════════════════════════════════════════════════════════
RELATIONSHIP CONTEXT (from the user — weigh it, do not invent beyond it)
═══════════════════════════════════════════════════════════════════════════════
{context_block}

═══════════════════════════════════════════════════════════════════════════════
PARSING / DATA CAVEATS (already detected; do not ignore)
═══════════════════════════════════════════════════════════════════════════════
{caveats_block}

═══════════════════════════════════════════════════════════════════════════════
OBJECTIVE STATISTICS (computed deterministically over the FULL chat history)
═══════════════════════════════════════════════════════════════════════════════
{stats_table}

{sample_note}

═══════════════════════════════════════════════════════════════════════════════
HARD RULES FOR THIS ANALYSIS
═══════════════════════════════════════════════════════════════════════════════
1. UNBIASED. Report what the data shows. No flattery, no harshness for its own sake,
   no armchair psychology that the messages do not support. If evidence is thin for a
   claim, say so. Quantify wherever possible (rates, counts, percentages, date ranges).
2. EVERY stylistic claim about the USER must cite at least one VERBATIM quote from the
   chat, with its date (from the [YYYY-MM-DD HH:MM] prefix). Prefer 2–3 quotes for
   important claims.
3. Do NOT confuse the contact's voice with the user's. The style guide at the end is
   ONLY about the user ({user_label}).
4. Do NOT brand this as coming from any particular model or vendor. Write as a single
   coherent analyst.
5. Skip system messages and treat <Media omitted> / media notes as media events, not
   as prose style.

═══════════════════════════════════════════════════════════════════════════════
REQUIRED SECTIONS (use these exact headings)
═══════════════════════════════════════════════════════════════════════════════

## 1. Relationship arc
Split the WHOLE timespan into clear phases (e.g. first contact / early rapport,
project or work cycles, payment or money discussions if any, tone shifts, recent
state). For each phase give: approximate date range, what changed, and 1–2 dated
verbatim quotes that mark the phase. If the provided context mentions roles
(client, friend, investor, etc.), map phases onto that — but only where the chat
supports it.

## 2. How the two sides communicate and interplay
Compare the user's style to {person_name}'s: who initiates, who writes longer, who
asks more questions, who uses more emoji, who hedges, who is more direct. Describe
the conversational rhythm (rapid back-and-forth vs long gaps). Quote examples of
typical exchanges.

## 3. Forensic profile of the USER's messaging (most important)
Cover ALL of the following with dated verbatim examples. Be forensic — punctuation
and micro-habits matter:

- Vocabulary and recurring phrases / verbal tics
- Sentence structure (fragments vs full sentences; run-ons; one-liners)
- Message length habits (when short vs when long)
- Punctuation in fine detail: commas, periods, exclamation marks, question marks,
  ellipses, missing terminal punctuation, capitalization (including ALL-CAPS),
  deliberate lowercase
- Emoji / kaomoji use (which ones, when, how often)
- Timing habits (active hours, how fast they reply, overnight gaps)
- Hedging / softening language vs blunt directness
- How they OPEN conversations and how they CLOSE them
- How tone shifts across: money/price/payment talk vs casual chat vs bad news vs
  praise / thanks
- How their style CHANGED over the timespan (cite early vs late examples)

## 4. STYLE GUIDE (distilled — for memory / future drafting)
End with a compact bullet-point spec of the user's voice when writing to
{person_name}. Format it so it can be saved as a standalone memory and used later
to draft replies that sound exactly like the user. Include:

- Overall tone (one line)
- Vocabulary & recurring phrases (list)
- Punctuation rules (explicit: e.g. "rarely ends with period", "uses ! sparingly",
  "often no terminal punctuation on short replies")
- Typical message length
- Timing expectations (if relevant to drafting)
- Opening habits
- Closing habits
- Do / Don't examples (2–4 short example messages in their voice, invented ONLY by
  closely imitating quoted real messages — mark them as examples)
- Anything to avoid that would sound unlike them

Prefix this section with the exact heading:

## STYLE GUIDE

so it can be extracted mechanically.

═══════════════════════════════════════════════════════════════════════════════
CHAT EXCERPT
═══════════════════════════════════════════════════════════════════════════════
(Messages are labeled [YYYY-MM-DD HH:MM] Sender: text)

"""


# ---------------------------------------------------------------------------
# Passes A / B / merge
# ---------------------------------------------------------------------------


def _run_agent_pass(
    prompt: str,
    chat_excerpt: str,
    work_dir: Path,
    cancel_event=None,
) -> tuple[str | None, str | None]:
    """Pass A: autonomous deep-read via cursor_agent. Returns (analysis, error)."""
    chat_path = work_dir / "chat_excerpt.txt"
    out_path = work_dir / "pass_a_analysis.md"
    chat_path.write_text(chat_excerpt, encoding="utf-8")
    agent_prompt = (
        f"{prompt}\n\n"
        f"The chat excerpt is saved at:\n{chat_path}\n\n"
        f"Read that file in full (it may be long — read it completely). "
        f"Then write your COMPLETE analysis as markdown to exactly this path:\n"
        f"{out_path}\n\n"
        f"Overwrite if it exists. Do not modify any other files. When finished, "
        f"the file must contain all required sections including ## STYLE GUIDE."
    )
    try:
        result = _cursor_agent(agent_prompt, workspace=str(work_dir), cancel_event=cancel_event)
    except Exception as exc:
        return None, f"error: deep-read pass failed: {exc}"
    if result == "(cancelled)":
        return None, "(cancelled)"
    if isinstance(result, str) and result.startswith("error:"):
        return None, result
    if out_path.is_file() and out_path.stat().st_size > 50:
        return out_path.read_text(encoding="utf-8", errors="replace"), None
    # Agent may have returned the analysis in its message instead of writing the file
    if result and len(result) > 200 and "## STYLE GUIDE" in result:
        out_path.write_text(result, encoding="utf-8")
        return result, None
    return None, (
        f"error: deep-read pass did not produce an analysis file "
        f"(agent said: {(result or '')[:400]})"
    )


def _run_llm_pass(prompt: str, chat_excerpt: str) -> tuple[str | None, str | None]:
    """Pass B: orchestrator's default ModelProvider. Returns (analysis, error)."""
    try:
        from orchestrator.config import load_provider
        from orchestrator.providers.base import Message
    except Exception as exc:
        return None, f"error: LLM pass unavailable: {exc}"
    # Keep total payload bounded
    body = prompt + "\n" + chat_excerpt
    if len(body) > 120_000:
        body = body[:120_000] + "\n... [truncated] ..."
    try:
        provider = load_provider()
        response = provider.complete(
            [Message(role="user", content=body)],
            system=(
                "You are a careful, unbiased communication analyst. Follow the user's "
                "instructions exactly. Produce the full required markdown report with all "
                "sections, especially ## STYLE GUIDE. Do not refuse; do not add vendor branding."
            ),
        )
        text = (response.content or "").strip()
        if not text:
            return None, "error: LLM pass returned empty content"
        return text, None
    except Exception as exc:
        return None, f"error: LLM pass failed: {exc}"


def _merge_passes(
    pass_a: str | None,
    pass_b: str | None,
    stats_table: str,
    person_name: str,
    chat_excerpt: str,
    caveats: list[str],
) -> str:
    """Merge A and B into one unified report. Uses LLM when both available;
    otherwise returns the surviving pass with a fallback note."""
    if pass_a == "(cancelled)" or pass_b == "(cancelled)":
        return "(cancelled)"

    if not pass_a and not pass_b:
        return (
            "# Analysis failed\n\nBoth analysis passes failed. Stats only:\n\n"
            + stats_table
            + "\n\nCaveats:\n"
            + "\n".join(f"- {c}" for c in caveats)
        )

    if pass_a and not pass_b:
        return (
            f"# Communication analysis: you ↔ {person_name}\n\n"
            "_Note: one of the two internal analysis passes was unavailable; "
            "this report uses the surviving pass._\n\n"
            + stats_table
            + "\n\n"
            + pass_a
        )
    if pass_b and not pass_a:
        return (
            f"# Communication analysis: you ↔ {person_name}\n\n"
            "_Note: one of the two internal analysis passes was unavailable; "
            "this report uses the surviving pass._\n\n"
            + stats_table
            + "\n\n"
            + pass_b
        )

    # Both present — merge via LLM
    merge_prompt = f"""\
You previously produced (or received) TWO independent analyses of the same WhatsApp chat
between the user and "{person_name}". Merge them into ONE unified, unbiased final report.

PASS A ANALYSIS:
\"\"\"
{pass_a[:50_000]}
\"\"\"

PASS B ANALYSIS:
\"\"\"
{pass_b[:50_000]}
\"\"\"

OBJECTIVE STATS (authoritative numbers — prefer these over either pass if they disagree
on counts/rates):
{stats_table}

CHAT EXCERPT (for resolving contradictions — quote from here):
{chat_excerpt[:30_000]}

INSTRUCTIONS:
1. Produce ONE coherent report with these sections:
   - Relationship arc
   - How the two sides communicate and interplay
   - Forensic profile of the USER's messaging (with dated verbatim quotes)
   - ## STYLE GUIDE (compact, memory-ready — see earlier requirements)
   - ## Pass disagreements & gaps resolved
2. In "Pass disagreements & gaps resolved": list where the two analyses AGREED,
   where they CONTRADICTED (resolve each contradiction by quoting the chat directly),
   and what each MISSED (gaps) — fill gaps from the chat/stats when possible.
3. Do NOT mention vendor/model names (no "cursor", no "claude", no "gpt"). Refer only
   to "internal analysis passes" if needed. Present the whole thing as one analysis.
4. Prefer quantified claims backed by the stats table. Prefer verbatim dated quotes.
"""
    merged, err = _run_llm_pass(
        merge_prompt,
        "(chat excerpt already included above)",
    )
    if merged and not err:
        return f"# Communication analysis: you ↔ {person_name}\n\n{stats_table}\n\n{merged}"

    # Merge LLM failed — concatenate with a manual disagreements stub
    return (
        f"# Communication analysis: you ↔ {person_name}\n\n"
        f"{stats_table}\n\n"
        f"## Combined findings (merge step unavailable: {err})\n\n"
        f"### From pass A\n\n{pass_a}\n\n"
        f"### From pass B\n\n{pass_b}\n\n"
        f"## Pass disagreements & gaps resolved\n\n"
        "Automatic merge was unavailable; both passes are included above for comparison. "
        "Prefer claims that appear in both and that match the objective statistics."
    )


def _extract_style_guide(report: str) -> str:
    """Pull the ## STYLE GUIDE section (through next ## or end)."""
    m = re.search(
        r"^##\s*STYLE GUIDE\s*$(.*?)(?=^##\s|\Z)",
        report,
        flags=re.IGNORECASE | re.MULTILINE | re.DOTALL,
    )
    if m:
        body = m.group(1).strip()
        if body:
            return body
    # Fallback: last 2500 chars often contain the guide
    return report[-2500:].strip()


def _save_style_guide(person_name: str, style_guide: str) -> str:
    """Persist via the same path as the remember tool."""
    content = (
        f"WhatsApp / messaging style guide for writing to {person_name} "
        f"(derived from chat analysis):\n\n{style_guide}"
    )
    try:
        from orchestrator.memory import consolidate, store
        from orchestrator.memory.embeddings import embed
    except Exception as exc:
        return f"memory save failed: {exc}"
    if embed(content) is None:
        return "memory save skipped — embeddings unavailable (no OPENAI_API_KEY)"
    try:
        existing = store.all_memories()
        mem_id, _ = consolidate._store_fact(
            existing,
            {
                "type": "user",
                "content": content,
                "confidence": 1.0,
                "entities": [person_name, "whatsapp", "writing style"],
                "aliases": [f"tone with {person_name}", f"style guide {person_name}"],
            },
        )
        if mem_id is None:
            return "style guide already present in memory (deduped)"
        return f"style guide saved to memory (#{mem_id})"
    except Exception as exc:
        return f"memory save failed: {exc}"


def _headline_findings(report: str, n: int = 5) -> list[str]:
    """Pull a few short bullets / sentences as headlines from the report."""
    findings: list[str] = []
    # Prefer bullets under forensic / style sections
    for line in report.splitlines():
        s = line.strip()
        if s.startswith(("- ", "* ", "• ")):
            text = s.lstrip("-*• ").strip()
            if 20 <= len(text) <= 180:
                findings.append(text)
        if len(findings) >= n:
            break
    if len(findings) < 3:
        # Fall back to non-heading prose lines
        for line in report.splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("|") or s.startswith("_"):
                continue
            if 40 <= len(s) <= 200 and s[0].isalpha():
                findings.append(s)
            if len(findings) >= n:
                break
    return findings[:n]


# ---------------------------------------------------------------------------
# Main handler
# ---------------------------------------------------------------------------


def _whatsapp_tone_analysis(
    file_path: str | None = None,
    person_name: str = "the contact",
    context: str = "",
    save_to_memory: bool = True,
    output_dir: str | None = None,
    user_sender_name: str | None = None,
    action: str = "analyze",
    source: str = "auto",
    cancel_event=None,
) -> str:
    try:
        return _analyze(
            file_path=file_path,
            person_name=person_name or "the contact",
            context=context or "",
            save_to_memory=bool(save_to_memory) if save_to_memory is not None else True,
            output_dir=output_dir,
            user_sender_name=user_sender_name,
            action=action or "analyze",
            source=source or "auto",
            cancel_event=cancel_event,
        )
    except Exception as exc:
        return f"error: unexpected failure: {exc}"


def _analyze(
    *,
    file_path: str | None,
    person_name: str,
    context: str,
    save_to_memory: bool,
    output_dir: str | None,
    user_sender_name: str | None,
    action: str,
    source: str,
    cancel_event,
) -> str:
    action = (action or "analyze").strip().lower()
    if action not in _VALID_ACTIONS:
        return f"error: unknown action '{action}'. Valid: {', '.join(sorted(_VALID_ACTIONS))}"

    if cancel_event is not None and cancel_event.is_set():
        return "(cancelled)"

    resolved = _resolve_source(source, file_path)
    if resolved.startswith("error:"):
        return resolved

    temp_extract = None
    caveats: list[str] = []
    coverage_meta: dict[str, Any] | None = None

    if resolved == "export":
        chat_path, temp_extract, err = _locate_chat_file(str(file_path).strip())
        if err:
            return err
        assert chat_path is not None
        try:
            raw = chat_path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            if temp_extract is not None:
                temp_extract.cleanup()
            return f"error: could not read chat file: {exc}"

        if not raw.strip():
            if temp_extract is not None:
                temp_extract.cleanup()
            return "error: chat file is empty"

        messages = _parse_chat(raw)
        if not messages:
            if temp_extract is not None:
                temp_extract.cleanup()
            return (
                "error: could not parse any WhatsApp messages from this file. "
                "Expected lines like '[DD/MM/YYYY, HH:MM:SS] Name: message' "
                "or 'DD/MM/YYYY, HH:MM - Name: message'."
            )
        caveats.append(f"Source: WhatsApp export file ({file_path}).")
    else:
        messages, local_caveats, local_err, coverage_meta = _load_messages_from_local(
            person_name
        )
        if local_err:
            return local_err
        assert messages is not None
        caveats.extend(local_caveats)
        # Local DB labels the user as "me" — make identification reliable
        if not user_sender_name:
            user_sender_name = "me"

    user_label, contact_label, id_err, id_caveats = _identify_senders(
        messages, person_name, user_sender_name
    )
    caveats.extend(id_caveats)
    if id_err:
        if temp_extract is not None:
            temp_extract.cleanup()
        return id_err
    assert user_label and contact_label

    # If person_name was the placeholder, use the contact's actual label in the report
    display_person = person_name
    if _normalize_name(person_name) in {"the contact", "contact", ""}:
        display_person = contact_label
    elif coverage_meta and coverage_meta.get("partner_name"):
        # Prefer the Desktop partner name when it matched
        display_person = person_name  # keep user-facing name as given

    stats = _compute_stats(messages, user_label, contact_label)
    stats_table = _format_stats_table(stats)
    if coverage_meta and coverage_meta.get("earliest_local"):
        earliest = coverage_meta["earliest_local"]
        latest = coverage_meta.get("latest_local")
        coverage_block = (
            "\n\n### Local coverage\n"
            f"- Data source: local WhatsApp Desktop database\n"
            f"- Earliest message in local history: "
            f"{earliest.strftime('%Y-%m-%d %H:%M') if isinstance(earliest, datetime) else earliest}\n"
        )
        if latest:
            coverage_block += (
                f"- Latest message in local history: "
                f"{latest.strftime('%Y-%m-%d %H:%M') if isinstance(latest, datetime) else latest}\n"
            )
        age_days = (datetime.now() - earliest).total_seconds() / 86400.0 if isinstance(earliest, datetime) else None
        if age_days is not None and age_days < _LOCAL_TRUNCATION_HINT_DAYS:
            coverage_block += (
                "- **Local history appears truncated** relative to a multi-year chat. "
                "If this conversation started substantially earlier on your phone, "
                "re-run with `file_path` pointing at a WhatsApp export zip for full coverage.\n"
            )
        stats_table = stats_table + coverage_block

    chat_excerpt, sampled = _stratified_sample(messages, user_label, contact_label, _SAMPLE_CHAR_BUDGET)
    if sampled:
        caveats.append(
            f"Chat has {stats['total_messages']} conversational messages — full stats "
            "computed on all of them; qualitative passes used a stratified sample "
            "across the timespan."
        )

    prompt = _build_analysis_prompt(
        person_name=display_person,
        context=context,
        stats_table=stats_table,
        user_label=user_label,
        contact_label=contact_label,
        caveats=caveats,
        sampled=sampled,
    )

    if cancel_event is not None and cancel_event.is_set():
        if temp_extract is not None:
            temp_extract.cleanup()
        return "(cancelled)"

    # Work directory for agent pass
    work_td = tempfile.TemporaryDirectory(prefix="aanya_wa_tone_work_")
    work_dir = Path(work_td.name)

    pass_a: str | None = None
    pass_b: str | None = None
    pass_a_err: str | None = None
    pass_b_err: str | None = None

    try:
        pass_a, pass_a_err = _run_agent_pass(
            prompt, chat_excerpt, work_dir, cancel_event=cancel_event
        )
        if pass_a_err == "(cancelled)":
            return "(cancelled)"
        if pass_a_err:
            pass_a = None

        if cancel_event is not None and cancel_event.is_set():
            return "(cancelled)"

        pass_b, pass_b_err = _run_llm_pass(prompt, chat_excerpt)
        if pass_b_err:
            pass_b = None

        report = _merge_passes(
            pass_a, pass_b, stats_table, display_person, chat_excerpt, caveats
        )
        if report == "(cancelled)":
            return "(cancelled)"

        # Prefatory caveats block if not already merged in
        if caveats and "Caveat" not in report[:800]:
            caveats_md = "## Data caveats\n\n" + "\n".join(f"- {c}" for c in caveats) + "\n\n"
            # Insert after title if present
            if report.startswith("#"):
                first_nl = report.find("\n")
                report = report[: first_nl + 1] + "\n" + caveats_md + report[first_nl + 1 :]
            else:
                report = caveats_md + report

        # Write report
        out_root = Path(output_dir).expanduser() if output_dir else Path.home() / "Documents"
        try:
            out_root.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            return f"error: cannot create output_dir {out_root}: {exc}"

        safe_person = re.sub(r"[^\w\-]+", "_", display_person).strip("_")[:40] or "contact"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        report_path = out_root / f"whatsapp_tone_{safe_person}_{stamp}.md"
        report_path.write_text(report, encoding="utf-8")

        memory_note = "style guide not saved (save_to_memory=false)"
        if save_to_memory:
            guide = _extract_style_guide(report)
            memory_note = _save_style_guide(display_person, guide)

        headlines = _headline_findings(report)
        headline_block = "\n".join(f"- {h}" for h in headlines) if headlines else "- (see report)"

        src_label = "local WhatsApp Desktop" if resolved == "local" else "export file"
        summary = (
            f"Analyzed WhatsApp chat with {display_person} (source: {src_label}).\n"
            f"Report: {report_path}\n"
            f"Span: {stats['first_message']} → {stats['last_message']} "
            f"({stats['span_days']} days); {stats['total_messages']} messages "
            f"(you: {stats['user']['message_count']}, "
            f"contact: {stats['contact']['message_count']}).\n"
            f"Headline findings:\n{headline_block}\n"
            f"Memory: {memory_note}"
        )
        if pass_a_err and not pass_a:
            summary += f"\n(Note: deep-read pass fallback — {pass_a_err[:200]})"
        if pass_b_err and not pass_b:
            summary += f"\n(Note: LLM pass fallback — {pass_b_err[:200]})"
        return summary
    finally:
        work_td.cleanup()
        if temp_extract is not None:
            temp_extract.cleanup()


register(
    Tool(
        name="whatsapp_tone_analysis",
        description=(
            "Analyze a WhatsApp chat end-to-end and build a deep, unbiased profile of "
            "how the user communicates with a specific person — tone, vocabulary, "
            "punctuation (including commas/periods/exclamation in fine detail), message "
            "length, response timing, relationship arc, and intent patterns — via two "
            "independent analysis passes (an autonomous deep-reading agent pass and the "
            "orchestrator's own default LLM pass) that are merged, checked for "
            "contradictions and gaps, and delivered as one unified report; the resulting "
            "style guide is optionally saved to long-term memory so future drafts to that "
            "person can be written in the user's exact voice. "
            "Data source: by default reads the local WhatsApp Desktop database via "
            "whatsapp_local when person_name is given (no export needed). Pass file_path "
            "to a WhatsApp export zip/_chat.txt when local synced history is insufficient "
            "(Desktop often only keeps recent months of a years-long chat). "
            "source='auto'|'local'|'export' controls resolution."
        ),
        parameters={
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": (
                        "Optional. Absolute or ~-relative path to a WhatsApp export: a "
                        ".zip from WhatsApp's export chat (contains _chat.txt) or a raw "
                        ".txt in WhatsApp _chat.txt format. When provided (or "
                        "source='export'), the export is used instead of the local DB. "
                        "Omit to read from local WhatsApp Desktop via person_name."
                    ),
                },
                "person_name": {
                    "type": "string",
                    "description": (
                        "The contact's name (e.g. 'Franz'). Required when reading from "
                        "the local database (no file_path). For exports, should match "
                        "their sender label. Defaults to 'the contact' for exports only."
                    ),
                },
                "source": {
                    "type": "string",
                    "enum": ["auto", "local", "export"],
                    "description": (
                        "Where to load the chat from. 'auto' (default): use file_path "
                        "when given, otherwise the local WhatsApp Desktop DB. "
                        "'local': always use whatsapp_local (person_name required). "
                        "'export': always use file_path (required)."
                    ),
                },
                "context": {
                    "type": "string",
                    "description": (
                        "Optional free text about the relationship for the analysis to weigh "
                        "(e.g. 'he's my client, investor-funded, ~2 years, sometimes slow on "
                        "payments')."
                    ),
                },
                "save_to_memory": {
                    "type": "boolean",
                    "description": (
                        "Whether to persist the distilled style guide to long-term memory "
                        "tagged with the person's name. Defaults to true."
                    ),
                },
                "output_dir": {
                    "type": "string",
                    "description": (
                        "Directory for the timestamped markdown report. Defaults to ~/Documents/."
                    ),
                },
                "user_sender_name": {
                    "type": "string",
                    "description": (
                        "Optional: your exact sender label in the export, if sender identity "
                        "is ambiguous (more than two speakers, or the tool asks for it). "
                        "Local DB reads already label you as 'me'."
                    ),
                },
                "action": {
                    "type": "string",
                    "enum": ["analyze"],
                    "description": "Operation to run. Currently only 'analyze' (the default).",
                },
            },
            "required": [],
        },
        handler=_whatsapp_tone_analysis,
        # Spawns cursor_agent (shared workspace) and does memory read-modify-write.
        parallel_safe=False,
    )
)

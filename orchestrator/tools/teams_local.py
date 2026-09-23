"""Microsoft Teams local chat parser — reads chat data straight off disk.

New Teams (2.1+, the WebView2-based desktop app) caches every conversation,
message and roster entry it has ever loaded in a Chromium IndexedDB backing
store (LevelDB) per signed-in profile. This tool reads that cache directly —
entirely local/offline, no network calls, no Teams/Graph API, no
credentials — using the hand-rolled LevelDB/Snappy/V8-ValueSerializer
readers under `orchestrator/tools/_teams_local/` (see that package's own
docstrings for the on-disk format details). It only ever reads a COPY of the
LevelDB directory (`_teams_local.snapshot` copies before parsing), so the
real Teams files are never opened for writing and this is safe to run while
Teams itself is open.

Teams' on-disk schema is undocumented, so the record shapes this tool relies
on (a reply-chain record with a `messageMap`, a thread-metadata record with
`members`/`threadProperties`, a roster record with `mri`/`displayName`) were
discovered empirically by decoding real local data, not from any spec —
matching this project's own "discovered empirically, nothing assumed fixed"
convention already established for the `_teams_local` helper package.

Multiple signed-in accounts (e.g. a work M365 account and a personal
Microsoft account) show up as separate WebView2 profiles, each with its own
IndexedDB — this tool discovers all of them and can filter to one via the
optional `account` argument (matched against the profile's origin, or the
signed-in user's own resolved email/UPN once known).
"""

from __future__ import annotations

import glob
import html as html_module
import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ._teams_local import records as rec
from ._teams_local import snapshot as snap_mod
from ._teams_local.indexeddb_keys import decode_key_prefix
from .base import Tool
from .registry import register

# ---------------------------------------------------------------------------
# Profile discovery
# ---------------------------------------------------------------------------

# New Teams is a WebView2 app; each signed-in profile gets its own EBWebView
# "WV2Profile_*" directory, each with its own IndexedDB. Only macOS's
# container layout is known/supported today — an unsupported platform (or
# Teams simply not installed) just means discovery finds nothing, which
# every action already reports cleanly rather than erroring.
_CONTAINER_GLOBS = [
    os.path.expanduser(
        "~/Library/Containers/com.microsoft.teams2/Data/Library/Application "
        "Support/Microsoft/MSTeams/EBWebView/WV2Profile_*/IndexedDB/*.indexeddb.leveldb"
    ),
]

# Only these origins carry actual Teams chat data. A WV2Profile's IndexedDB
# directory can also hold an unrelated origin (e.g. SharePoint/OneDrive) —
# this tool has nothing to do with those and must not touch them.
_CHAT_ORIGIN_HOSTS = {"teams.microsoft.com", "teams.live.com"}
_HOST_LABELS = {"teams.microsoft.com": "work/school", "teams.live.com": "personal"}

_ORIGIN_RE = re.compile(r"^https?_(?P<host>.+)_\d+\.indexeddb\.leveldb$")


@dataclass
class _Profile:
    label: str  # e.g. "WV2Profile_tfw"
    origin_host: str  # e.g. "teams.microsoft.com"
    path: str


def _discover_profiles() -> list[_Profile]:
    profiles: list[_Profile] = []
    seen_paths: set[str] = set()
    for pattern in _CONTAINER_GLOBS:
        for path in sorted(glob.glob(pattern)):
            if not os.path.isdir(path) or path in seen_paths:
                continue
            m = _ORIGIN_RE.match(os.path.basename(path))
            if not m or m.group("host") not in _CHAT_ORIGIN_HOSTS:
                continue
            # The profile directory is IndexedDB's own parent's parent, e.g.
            # .../WV2Profile_tfw/IndexedDB/https_teams.microsoft.com_0.indexeddb.leveldb
            profile_dir = os.path.basename(os.path.dirname(os.path.dirname(path)))
            profiles.append(_Profile(label=profile_dir, origin_host=m.group("host"), path=path))
            seen_paths.add(path)
    return profiles


# ---------------------------------------------------------------------------
# Parsing a single profile's IndexedDB into conversations/messages/people
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")


def _html_to_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = _TAG_RE.sub(" ", value)
    text = html_module.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _fmt_ts(ms: object) -> str | None:
    try:
        ms_f = float(ms)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if ms_f <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms_f / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OSError, OverflowError, ValueError):
        return None


def _looks_like_email(s: object) -> bool:
    return isinstance(s, str) and "@" in s and "." in s.split("@")[-1]


def _looks_like_person_mri(mri: object) -> bool:
    """Filters out thread/conversation ids that sometimes show up in the same
    id-shaped fields as real people (e.g. a system message whose `creator`
    is the conversation itself) — real people/bot mris look like `8:...` or
    `28:...`; group/meeting thread ids look like `19:...@thread.v2` etc."""
    if not isinstance(mri, str) or not mri:
        return False
    if mri.startswith("19:") or "@thread." in mri or "@unq.gbl.spaces" in mri or "@meeting." in mri:
        return False
    return True


def _people_from_avatar_info(avatar_info: object) -> list[dict]:
    """`chatTitle.avatarUsersInfo` (present on some cached conversation
    records) directly carries {mri, displayName, email} for each other
    participant — a richer, more reliable identity source than the separate
    roster/people object store, so it's harvested wherever it's found."""
    out: list[dict] = []
    if not isinstance(avatar_info, dict):
        return out
    for entry in avatar_info.values():
        if not isinstance(entry, dict):
            continue
        mri = entry.get("mri")
        name = entry.get("displayName")
        if not _looks_like_person_mri(mri) or not isinstance(name, str):
            continue
        email = entry.get("email") if _looks_like_email(entry.get("email")) else None
        out.append({"mri": mri, "name": name, "email": email, "upn": None, "type": entry.get("type")})
    return out


@dataclass
class _Message:
    conversation_id: str
    message_id: str
    sequence_id: float
    timestamp_ms: float
    sender_mri: str | None
    sender_name: str | None
    content_text: str
    message_type: str | None
    reply_chain_id: str | None
    is_self: bool


@dataclass
class _Conversation:
    conversation_id: str
    title: str | None = None
    participant_mris: set = field(default_factory=set)
    last_activity_ms: float = 0.0
    message_count: int = 0


@dataclass
class _ParsedProfile:
    profile: _Profile
    conversations: dict = field(default_factory=dict)  # id -> _Conversation
    messages: list = field(default_factory=list)  # list[_Message]
    people: dict = field(default_factory=dict)  # mri -> dict(name,email,upn,type)
    self_mri: str | None = None
    self_name: str | None = None
    self_email: str | None = None
    total_live_keys: int = 0
    decoded_records: int = 0
    error: str | None = None


def _person_from_record(d: dict) -> dict | None:
    mri = d.get("mri") or d.get("objectId")
    name = d.get("displayName")
    if not mri or not name:
        return None
    email = d.get("$$email") if _looks_like_email(d.get("$$email")) else None
    upn = d.get("userPrincipalName")
    if email is None and _looks_like_email(upn):
        email = upn
    return {"mri": mri, "name": name, "email": email, "upn": upn if isinstance(upn, str) else None, "type": d.get("type")}


def _conversation_from_thread_record(d: dict) -> tuple[_Conversation, list[dict]] | None:
    """Returns (conversation, people harvested from this record) or None if
    `d` isn't shaped like a thread/conversation-metadata record."""
    conv_id = d.get("id")
    if not isinstance(conv_id, str) or "lastMessageTimeUtc" not in d:
        return None
    people: list[dict] = []
    chat_title = d.get("chatTitle")
    title: str | None = None
    if isinstance(chat_title, str) and chat_title.strip():
        title = chat_title
    elif isinstance(chat_title, dict):
        short_title = chat_title.get("shortTitle")
        title = short_title if isinstance(short_title, str) and short_title.strip() else None
        people.extend(_people_from_avatar_info(chat_title.get("avatarUsersInfo")))
    if not title:
        tp = d.get("threadProperties")
        if isinstance(tp, dict):
            topic = tp.get("topic")
            title = topic if isinstance(topic, str) and topic.strip() else None
    participants: set = set()
    members = d.get("members")
    if isinstance(members, dict):
        for m in members.values():
            if isinstance(m, dict) and _looks_like_person_mri(m.get("id")):
                participants.add(m["id"])
    participants.update(p["mri"] for p in people)
    conv = _Conversation(conversation_id=conv_id, title=title, participant_mris=participants)
    try:
        conv.last_activity_ms = float(d.get("lastMessageTimeUtc") or 0)
    except (TypeError, ValueError):
        conv.last_activity_ms = 0.0
    return conv, people


def _messages_from_reply_chain(d: dict) -> list[_Message]:
    conv_id = d.get("conversationId")
    message_map = d.get("messageMap")
    if not isinstance(conv_id, str) or not isinstance(message_map, dict):
        return []
    out: list[_Message] = []
    for m in message_map.values():
        if not isinstance(m, dict) or not isinstance(m.get("id"), str):
            continue
        try:
            seq = float(m.get("sequenceId") or 0)
        except (TypeError, ValueError):
            seq = 0.0
        try:
            ts = float(m.get("originalArrivalTime") or m.get("clientArrivalTime") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        content = m.get("content")
        out.append(
            _Message(
                conversation_id=conv_id,
                message_id=m["id"],
                sequence_id=seq,
                timestamp_ms=ts,
                sender_mri=m.get("creator") if isinstance(m.get("creator"), str) else None,
                sender_name=m.get("imDisplayName") or m.get("fromDisplayNameInToken"),
                content_text=_html_to_text(content) if isinstance(content, str) else "",
                message_type=m.get("messageType") if isinstance(m.get("messageType"), str) else None,
                reply_chain_id=d.get("replyChainId") if isinstance(d.get("replyChainId"), str) else None,
                is_self=bool(m.get("isSentByCurrentUser")),
            )
        )
    return out


def _parse_profile(profile: _Profile) -> _ParsedProfile:
    parsed = _ParsedProfile(profile=profile)
    snap = snap_mod.snapshot_and_read(profile.path)
    try:
        if snap.error:
            parsed.error = snap.error
            return parsed
        parsed.total_live_keys = len(snap.live)

        people: dict[str, dict] = {}
        conversations: dict[str, _Conversation] = {}
        raw_messages: dict[tuple, _Message] = {}  # (conv_id, message_id) -> best _Message

        for user_key, value in snap.live.items():
            kp = decode_key_prefix(user_key)
            if kp is None or not kp.is_object_store_data:
                continue
            dr = rec.decode_record(user_key, value)
            if not dr.decode_ok or not isinstance(dr.structured, dict):
                continue
            parsed.decoded_records += 1
            d = dr.structured

            if isinstance(d.get("messageMap"), dict) and isinstance(d.get("conversationId"), str):
                for msg in _messages_from_reply_chain(d):
                    key = (msg.conversation_id, msg.message_id)
                    existing = raw_messages.get(key)
                    if existing is None or msg.sequence_id >= existing.sequence_id:
                        raw_messages[key] = msg
                continue

            if "mri" in d and isinstance(d.get("displayName"), str):
                person = _person_from_record(d)
                if person:
                    people[person["mri"]] = person
                continue

            thread_result = _conversation_from_thread_record(d)
            if thread_result is not None:
                conv, harvested_people = thread_result
                for person in harvested_people:
                    people.setdefault(person["mri"], person)
                existing_conv = conversations.get(conv.conversation_id)
                if existing_conv is None or conv.last_activity_ms >= existing_conv.last_activity_ms:
                    conversations[conv.conversation_id] = conv

        # Fold message-derived stats (count, last activity, participants)
        # into conversations — including conversations that have messages
        # but no separately-cached thread-metadata record.
        for msg in raw_messages.values():
            conv = conversations.get(msg.conversation_id)
            if conv is None:
                conv = _Conversation(conversation_id=msg.conversation_id)
                conversations[msg.conversation_id] = conv
            conv.message_count += 1
            conv.last_activity_ms = max(conv.last_activity_ms, msg.timestamp_ms)
            if _looks_like_person_mri(msg.sender_mri):
                conv.participant_mris.add(msg.sender_mri)
            if msg.is_self and _looks_like_person_mri(msg.sender_mri):
                parsed.self_mri = msg.sender_mri

        parsed.people = people
        parsed.conversations = conversations
        parsed.messages = sorted(raw_messages.values(), key=lambda m: m.timestamp_ms)

        if parsed.self_mri and parsed.self_mri in people:
            parsed.self_name = people[parsed.self_mri]["name"]
            parsed.self_email = people[parsed.self_mri]["email"]
        return parsed
    finally:
        snap_mod.cleanup(snap)


# ---------------------------------------------------------------------------
# Per-process cache — a profile's LevelDB can be tens of MB; avoid re-copying
# and re-decoding it on every single action call within one run. Invalidated
# by the newest mtime among the directory's own files, so it stays correct
# if Teams writes new data mid-run rather than silently going stale forever.
# ---------------------------------------------------------------------------

_CACHE: dict[str, tuple[float, _ParsedProfile]] = {}
_CACHE_LOCK = threading.Lock()


def _dir_fingerprint(path: str) -> float:
    try:
        return max((os.path.getmtime(os.path.join(path, n)) for n in os.listdir(path)), default=0.0)
    except OSError:
        return 0.0


def _get_parsed(profile: _Profile) -> _ParsedProfile:
    fingerprint = _dir_fingerprint(profile.path)
    with _CACHE_LOCK:
        cached = _CACHE.get(profile.path)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
    parsed = _parse_profile(profile)
    with _CACHE_LOCK:
        _CACHE[profile.path] = (fingerprint, parsed)
    return parsed


def _select_profiles(account: str | None) -> list[_Profile]:
    profiles = _discover_profiles()
    if not account:
        return profiles
    needle = account.strip().lower()
    matched = []
    for p in profiles:
        parsed = _get_parsed(p)
        haystacks = [p.origin_host.lower(), p.label.lower(), _HOST_LABELS.get(p.origin_host, "").lower()]
        if parsed.self_email:
            haystacks.append(parsed.self_email.lower())
        if parsed.self_name:
            haystacks.append(parsed.self_name.lower())
        if any(needle in h for h in haystacks):
            matched.append(p)
    return matched


def _account_label(profile: _Profile, parsed: _ParsedProfile) -> str:
    host_label = _HOST_LABELS.get(profile.origin_host, profile.origin_host)
    who = parsed.self_email or parsed.self_name
    return f"{host_label} ({who})" if who else f"{host_label} ({profile.origin_host})"


# ---------------------------------------------------------------------------
# Conversation title / participant resolution
# ---------------------------------------------------------------------------


def _resolve_person(mri: str, people: dict) -> dict:
    p = people.get(mri)
    if p:
        return {"name": p["name"], "email": p["email"], "mri": mri}
    return {"name": mri, "email": None, "mri": mri}


def _conversation_title(conv: _Conversation, people: dict, self_mri: str | None) -> str:
    if conv.title:
        return conv.title
    others = conv.participant_mris - ({self_mri} if self_mri else set())
    names = [_resolve_person(mri, people)["name"] for mri in sorted(others)]
    if not names:
        return "(unnamed conversation)"
    if len(names) <= 3:
        return ", ".join(names)
    return ", ".join(names[:3]) + f" +{len(names) - 3} more"


def _conversation_summary(conv: _Conversation, parsed: _ParsedProfile) -> dict:
    others = conv.participant_mris - ({parsed.self_mri} if parsed.self_mri else set())
    return {
        "conversation_id": conv.conversation_id,
        "title": _conversation_title(conv, parsed.people, parsed.self_mri),
        "participants": [_resolve_person(mri, parsed.people) for mri in sorted(others)],
        "last_activity": _fmt_ts(conv.last_activity_ms),
        "message_count": conv.message_count,
        "account": _account_label(parsed.profile, parsed),
    }


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def _act_list_chats(account: str | None, limit: int) -> str:
    profiles = _select_profiles(account)
    if not profiles:
        return json.dumps(_no_profiles_result(account))
    chats = []
    for p in profiles:
        parsed = _get_parsed(p)
        if parsed.error:
            continue
        chats.extend(_conversation_summary(c, parsed) for c in parsed.conversations.values())
    chats.sort(key=lambda c: c["last_activity"] or "", reverse=True)
    return json.dumps({"conversation_count": len(chats), "conversations": chats[: max(1, limit)]}, indent=2)


def _find_conversation(
    conversation_id: str | None, participant_name: str | None, profiles: list[_Profile]
) -> tuple[_Conversation | None, _ParsedProfile | None]:
    if conversation_id:
        for p in profiles:
            parsed = _get_parsed(p)
            conv = parsed.conversations.get(conversation_id)
            if conv is not None:
                return conv, parsed
        return None, None
    if participant_name:
        needle = participant_name.strip().lower()
        best: tuple[_Conversation, _ParsedProfile] | None = None
        for p in profiles:
            parsed = _get_parsed(p)
            for conv in parsed.conversations.values():
                title = _conversation_title(conv, parsed.people, parsed.self_mri).lower()
                name_hit = needle in title
                if not name_hit:
                    for mri in conv.participant_mris:
                        person = _resolve_person(mri, parsed.people)
                        if needle in (person["name"] or "").lower() or needle in (person["email"] or "").lower():
                            name_hit = True
                            break
                if name_hit and (best is None or conv.last_activity_ms > best[0].last_activity_ms):
                    best = (conv, parsed)
        if best:
            return best
    return None, None


def _act_get_chat_history(
    conversation_id: str | None, participant_name: str | None, account: str | None, limit: int
) -> str:
    if not conversation_id and not participant_name:
        return "error: provide either conversation_id or participant_name"
    profiles = _select_profiles(account)
    if not profiles:
        return json.dumps(_no_profiles_result(account))
    conv, parsed = _find_conversation(conversation_id, participant_name, profiles)
    if conv is None or parsed is None:
        return json.dumps(
            {
                "error": "no matching conversation found",
                "searched": {"conversation_id": conversation_id, "participant_name": participant_name},
            }
        )
    msgs = [m for m in parsed.messages if m.conversation_id == conv.conversation_id]
    msgs.sort(key=lambda m: m.timestamp_ms)
    tail = msgs[-max(1, limit) :]
    out_messages = []
    for m in tail:
        sender = _resolve_person(m.sender_mri, parsed.people) if m.sender_mri else {"name": None, "email": None, "mri": None}
        out_messages.append(
            {
                "message_id": m.message_id,
                "timestamp": _fmt_ts(m.timestamp_ms),
                "sender_name": sender["name"],
                "sender_email": sender["email"],
                "content": m.content_text,
                "message_type": m.message_type,
                "reply_chain_id": m.reply_chain_id,
                "is_self": m.is_self,
            }
        )
    return json.dumps(
        {
            "conversation": _conversation_summary(conv, parsed),
            "message_count_returned": len(out_messages),
            "message_count_total": len(msgs),
            "messages": out_messages,
        },
        indent=2,
    )


def _act_search_messages(query: str, account: str | None, limit: int) -> str:
    if not query or not query.strip():
        return "error: query is required"
    needle = query.strip().lower()
    profiles = _select_profiles(account)
    if not profiles:
        return json.dumps(_no_profiles_result(account))
    matches = []
    for p in profiles:
        parsed = _get_parsed(p)
        if parsed.error:
            continue
        for m in parsed.messages:
            if needle not in m.content_text.lower():
                continue
            conv = parsed.conversations.get(m.conversation_id)
            sender = _resolve_person(m.sender_mri, parsed.people) if m.sender_mri else {"name": None, "email": None}
            matches.append(
                {
                    "conversation_id": m.conversation_id,
                    "conversation_title": _conversation_title(conv, parsed.people, parsed.self_mri)
                    if conv
                    else m.conversation_id,
                    "timestamp": _fmt_ts(m.timestamp_ms),
                    "sender_name": sender["name"],
                    "content": m.content_text,
                    "account": _account_label(p, parsed),
                }
            )
    matches.sort(key=lambda x: x["timestamp"] or "", reverse=True)
    return json.dumps({"query": query, "match_count": len(matches), "matches": matches[: max(1, limit)]}, indent=2)


def _act_get_status(account: str | None) -> str:
    profiles = _discover_profiles()
    if not profiles:
        return json.dumps(_no_profiles_result(account))
    if account:
        selected_paths = {p.path for p in _select_profiles(account)}
    else:
        selected_paths = None
    out = []
    for p in profiles:
        parsed = _get_parsed(p)
        entry = {
            "profile": p.label,
            "origin": p.origin_host,
            "account_type": _HOST_LABELS.get(p.origin_host, "unknown"),
            "matches_filter": (selected_paths is None) or (p.path in selected_paths),
            "path": p.path,
            "error": parsed.error,
        }
        if not parsed.error:
            # Last on-disk sync time (LevelDB file mtimes) vs. the latest
            # cached message's own timestamp — these can differ (e.g. Teams
            # synced/compacted the store without new messages arriving).
            entry.update(
                {
                    "signed_in_as": {"name": parsed.self_name, "email": parsed.self_email},
                    "last_sync_time": _fmt_ts(_dir_fingerprint(p.path) * 1000),
                    "conversation_count": len(parsed.conversations),
                    "message_count": len(parsed.messages),
                    "known_people_count": len(parsed.people),
                    "total_live_records_scanned": parsed.total_live_keys,
                    "decoded_records": parsed.decoded_records,
                }
            )
            latest_msg_ms = max((m.timestamp_ms for m in parsed.messages), default=0.0)
            entry["last_message_activity"] = _fmt_ts(latest_msg_ms)
        out.append(entry)
    return json.dumps({"profiles_found": len(profiles), "profiles": out}, indent=2)


def _no_profiles_result(account: str | None) -> dict:
    return {
        "error": (
            f"no Teams profile found matching account filter {account!r}"
            if account
            else "no local Microsoft Teams profile/chat data found on this machine "
            "(expected under ~/Library/Containers/com.microsoft.teams2/... — "
            "is the new Teams desktop app installed and signed in?)"
        ),
    }


_VALID_ACTIONS = frozenset({"list_chats", "get_chat_history", "search_messages", "get_status"})


def _teams_local(
    action: str,
    conversation_id: str | None = None,
    participant_name: str | None = None,
    query: str | None = None,
    account: str | None = None,
    limit: int | None = None,
) -> str:
    if action not in _VALID_ACTIONS:
        return f"error: unknown action '{action}'. Valid actions: {', '.join(sorted(_VALID_ACTIONS))}"
    try:
        if action == "list_chats":
            return _act_list_chats(account, limit or 50)
        if action == "get_chat_history":
            return _act_get_chat_history(conversation_id, participant_name, account, limit or 50)
        if action == "search_messages":
            return _act_search_messages(query or "", account, limit or 30)
        if action == "get_status":
            return _act_get_status(account)
        return f"error: unhandled action: {action}"
    except Exception as exc:  # noqa: BLE001 — always return a clean error string, never raise
        return f"error: {exc}"


register(
    Tool(
        name="teams_local",
        description=(
            "Reads Microsoft Teams chat data directly from the local on-disk cache "
            "(new Teams desktop app, WebView2-based) — entirely offline, no Teams/Graph "
            "API, no credentials needed. Use for anything about the user's Teams "
            "conversations/messages/contacts that can be answered from what Teams has "
            "already synced locally: listing chats, reading recent message history for a "
            "chat or person, searching past messages by keyword, or checking which Teams "
            "accounts/profiles are present on this machine. Actions: "
            "list_chats (all direct/group/channel/meeting chats with participants, last "
            "activity, message counts), get_chat_history (recent messages for a "
            "conversation_id or participant_name, with sender/timestamp/content), "
            "search_messages (keyword search across all cached messages), get_status "
            "(which Teams profiles/accounts were detected, message/conversation counts). "
            "Only sees what Teams has already cached locally — it cannot fetch anything "
            "Teams itself hasn't synced yet, and it never modifies Teams' own data."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "One of: list_chats, get_chat_history, search_messages, get_status.",
                },
                "conversation_id": {
                    "type": "string",
                    "description": (
                        "Teams conversation/thread id (as returned by list_chats) for "
                        "get_chat_history. Takes precedence over participant_name."
                    ),
                },
                "participant_name": {
                    "type": "string",
                    "description": (
                        "For get_chat_history: a person's name/email or a group chat's "
                        "title (case-insensitive substring match) to look up the "
                        "conversation when conversation_id isn't known."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": "Keyword/phrase to search for (search_messages). Required for that action.",
                },
                "account": {
                    "type": "string",
                    "description": (
                        "Optional filter to a specific signed-in Teams account/profile — "
                        "matched against the account's email, display name, or account "
                        "type ('work/school' or 'personal'). Omit to search all detected "
                        "accounts."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "Max results to return. Defaults: 50 for list_chats/get_chat_history, "
                        "30 for search_messages."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_teams_local,
        # Reads the local Teams on-disk cache — Mac/local-machine only, not
        # reachable over the shell bridge.
        runs_on="device",
        bridgeable=False,
    )
)

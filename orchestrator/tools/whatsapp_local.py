"""WhatsApp Desktop (macOS) offline chat reader.

Reads ChatStorage.sqlite from the local WhatsApp Desktop container — no
WhatsApp API, no network, no credentials. The live database is NEVER opened
for writing and is never queried in place: ChatStorage.sqlite plus its
`-wal`/`-shm` sidecars (if present) are copied into a unique `/tmp`
directory first, then that snapshot is opened with SQLite URI `mode=ro`.
Only SELECT statements are executed against the snapshot. WhatsApp Desktop
can stay running; this tool cannot lock or mutate its files.

Schema is the macOS/iOS Core Data layout (`ZWAMESSAGE`, `ZWACHATSESSION`,
…); timestamps are Cocoa (seconds since 2001-01-01 UTC).
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .base import Tool
from .registry import register

# Apple Cocoa/Core Data epoch: 2001-01-01 00:00:00 UTC.
_COCOA_EPOCH = 978_307_200
# Reject converted timestamps outside 2001–2100 (catches ms/ns garbage).
_UNIX_MIN = _COCOA_EPOCH
_UNIX_MAX = 4_102_444_800  # 2100-01-01 UTC

_PRIMARY_REL = Path(
    "Library/Group Containers/group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite"
)
_FALLBACK_ROOTS = (
    Path("Library/Group Containers"),
    Path("Library/Containers/net.whatsapp.WhatsApp"),
)
_SIDECARS = ("", "-wal", "-shm")
_MAX_WALK_DEPTH = 6

# Tests point discovery at a fake home; production always uses Path.home().
_HOME_OVERRIDE: Path | None = None

_WRITE_HEAD = re.compile(
    r"^\s*(?:INSERT|UPDATE|DELETE|REPLACE|DROP|ALTER|CREATE|VACUUM|PRAGMA|"
    r"ATTACH|DETACH|REINDEX|ANALYZE|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|"
    r"WITH\s+RECURSIVE)\b",
    re.IGNORECASE,
)
_SELECT_HEAD = re.compile(r"^\s*(?:SELECT|WITH)\b", re.IGNORECASE)

_SESSION_KINDS = {
    0: "direct",
    1: "group",
    2: "broadcast",
    3: "status",
    4: "community",
    5: "other",
}

_MESSAGE_TYPES = {
    0: "text",
    1: "image",
    2: "video",
    3: "audio",
    4: "contact",
    5: "location",
    6: "system",
    7: "link",
    8: "document",
    10: "call",
    11: "sticker",
    14: "deleted",
    15: "gif",
}

_VALID_ACTIONS = frozenset(
    {"list_chats", "get_chat_history", "search_messages", "get_status"}
)

_FUZZY_FLOOR = 0.62


def _home() -> Path:
    return Path(_HOME_OVERRIDE) if _HOME_OVERRIDE is not None else Path.home()


def _assert_readonly_sql(sql: str) -> None:
    """Refuse anything that isn't a SELECT/CTE. PRAGMA is blocked even on the
    snapshot — some pragmas write (journal_mode, wal_checkpoint) and the
    contract is zero writes against WhatsApp data, including copies."""
    if _WRITE_HEAD.search(sql) or not _SELECT_HEAD.search(sql):
        raise RuntimeError(
            f"refused: only SELECT queries are allowed, got: {sql.strip()[:80]!r}"
        )


class _ReadOnlyConnection:
    """sqlite3 connection that will not execute write SQL."""

    def __init__(self, con: sqlite3.Connection) -> None:
        self._con = con

    def execute(self, sql: str, params: tuple | list | dict = ()) -> sqlite3.Cursor:
        _assert_readonly_sql(sql)
        return self._con.execute(sql, params)

    def close(self) -> None:
        self._con.close()


def cocoa_to_iso(value: Any) -> str | None:
    """Convert a Core Data / Cocoa timestamp to UTC ISO-8601 (`…Z`)."""
    if value is None:
        return None
    try:
        cocoa = float(value)
    except (TypeError, ValueError):
        return None
    if cocoa <= 0:
        return None
    unix = cocoa + _COCOA_EPOCH
    if unix < _UNIX_MIN or unix > _UNIX_MAX:
        return None
    try:
        return datetime.fromtimestamp(unix, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return None


def _session_kind(session_type: Any, jid: str | None, group_info: Any) -> str:
    if isinstance(jid, str):
        if jid.endswith("@g.us"):
            return "group"
        if "status" in jid:
            return "status"
    if group_info not in (None, 0):
        return "group"
    try:
        return _SESSION_KINDS.get(int(session_type), "unknown")
    except (TypeError, ValueError):
        return "unknown"


def _message_type_label(raw: Any) -> str:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return "unknown"
    return _MESSAGE_TYPES.get(n, f"type_{n}")


def find_chat_storage(home: Path | None = None) -> Path | None:
    """Locate ChatStorage.sqlite. Primary path first, then a bounded walk of
    the WhatsApp Group Containers / app Containers trees."""
    root = Path(home) if home is not None else _home()
    primary = root / _PRIMARY_REL
    if primary.is_file():
        return primary

    found: list[Path] = []
    for rel in _FALLBACK_ROOTS:
        base = root / rel
        if not base.is_dir():
            continue
        base_depth = len(base.parts)
        try:
            for dirpath, dirnames, filenames in os.walk(base):
                depth = len(Path(dirpath).parts) - base_depth
                if depth >= _MAX_WALK_DEPTH:
                    dirnames.clear()
                    continue
                if "ChatStorage.sqlite" in filenames:
                    found.append(Path(dirpath) / "ChatStorage.sqlite")
        except OSError:
            continue
    if not found:
        return None
    found.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
    return found[0]


def _copy_sidecars(src: Path, dest_dir: Path) -> Path:
    """Copy sqlite + wal + shm into dest_dir. Returns the copied main db path."""
    dest_main = dest_dir / src.name
    copied_any = False
    for suffix in _SIDECARS:
        piece = Path(str(src) + suffix) if suffix else src
        if piece.is_file():
            shutil.copy2(piece, dest_dir / piece.name)
            copied_any = True
    if not copied_any:
        raise FileNotFoundError(f"no ChatStorage files at {src}")
    return dest_main


@contextmanager
def open_snapshot(src: Path) -> Iterator[_ReadOnlyConnection]:
    """Copy the live DB (and WAL/SHM) to /tmp, open the copy read-only, clean up."""
    try:
        tmp = tempfile.TemporaryDirectory(prefix="aanya_whatsapp_", dir="/tmp")
    except (OSError, FileNotFoundError):
        tmp = tempfile.TemporaryDirectory(prefix="aanya_whatsapp_")
    con: sqlite3.Connection | None = None
    try:
        dest = _copy_sidecars(src, Path(tmp.name))
        uri = f"file:{dest}?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
        yield _ReadOnlyConnection(con)
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
        tmp.cleanup()


def _table_names(con: _ReadOnlyConnection) -> set[str]:
    rows = con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {r[0] for r in rows}


def _columns_from_create_sql(sql: str | None) -> set[str]:
    if not sql:
        return set()
    start = sql.find("(")
    if start < 0:
        return set()
    body = sql[start + 1 :]
    cols: set[str] = set()
    skip = {"PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "CONSTRAINT"}
    for part in body.split(","):
        token = part.strip().split()[0].strip("\"[]`") if part.strip() else ""
        if token and token.upper() not in skip:
            cols.add(token)
    return cols


def _columns(con: _ReadOnlyConnection, table: str) -> set[str]:
    row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return _columns_from_create_sql(row[0] if row else None)


def _qual(table_alias: str, col: str, available: set[str], as_name: str | None = None) -> str:
    alias = as_name or col
    if col in available:
        return f"{table_alias}.{col} AS {alias}"
    return f"NULL AS {alias}"


def _row_dict(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {}
    return {k: row[k] for k in row.keys()}


def _contact_name_map(con: _ReadOnlyConnection, tables: set[str]) -> dict[str, str]:
    """JID → best display name from push names, group members, address book."""
    names: dict[str, str] = {}
    if "ZWAPROFILEPUSHNAME" in tables:
        cols = _columns(con, "ZWAPROFILEPUSHNAME")
        if "ZJID" in cols and "ZPUSHNAME" in cols:
            for r in con.execute(
                "SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME "
                "WHERE ZJID IS NOT NULL AND ZPUSHNAME IS NOT NULL"
            ):
                jid, name = r[0], str(r[1]).strip()
                if jid and name:
                    names[jid] = name
    if "ZWAGROUPMEMBER" in tables:
        cols = _columns(con, "ZWAGROUPMEMBER")
        if "ZMEMBERJID" in cols and "ZCONTACTNAME" in cols:
            for r in con.execute(
                "SELECT ZMEMBERJID, ZCONTACTNAME FROM ZWAGROUPMEMBER "
                "WHERE ZMEMBERJID IS NOT NULL AND ZCONTACTNAME IS NOT NULL"
            ):
                jid, name = r[0], str(r[1]).strip()
                if jid and name and jid not in names:
                    names[jid] = name
    if "ZWAADDRESSBOOKCONTACT" in tables:
        cols = _columns(con, "ZWAADDRESSBOOKCONTACT")
        jid_col = next((c for c in ("ZWHATSAPPID", "ZJID", "ZCONTACTJID") if c in cols), None)
        name_col = next((c for c in ("ZFULLNAME", "ZNAME", "ZGIVENNAME") if c in cols), None)
        if jid_col and name_col:
            for r in con.execute(
                f"SELECT {jid_col}, {name_col} FROM ZWAADDRESSBOOKCONTACT "
                f"WHERE {jid_col} IS NOT NULL AND {name_col} IS NOT NULL"
            ):
                jid, name = r[0], str(r[1]).strip()
                if jid and name:
                    names[jid] = name
    return names


def _name_score(needle: str, hay: str | None) -> float:
    n = (needle or "").strip().lower()
    h = (hay or "").strip().lower()
    if not n or not h:
        return 0.0
    if n == h:
        return 1.0
    if n in h:
        return 0.90 + 0.10 * (len(n) / max(len(h), 1))
    return difflib.SequenceMatcher(None, n, h).ratio()


def _resolve_chat(
    chats: list[dict[str, Any]],
    chat_jid: str | None,
    contact_name: str | None,
) -> dict[str, Any] | None:
    if chat_jid:
        needle = chat_jid.strip().lower()
        for c in chats:
            jid = (c.get("jid") or "").lower()
            if jid == needle or needle in jid:
                return c
    if contact_name:
        best: tuple[float, dict[str, Any]] | None = None
        for c in chats:
            score = max(
                _name_score(contact_name, c.get("partner_name")),
                _name_score(contact_name, c.get("jid")),
            )
            if score >= _FUZZY_FLOOR and (best is None or score > best[0]):
                best = (score, c)
        if best:
            return best[1]
    return None


def _load_chats(con: _ReadOnlyConnection) -> list[dict[str, Any]]:
    tables = _table_names(con)
    if "ZWACHATSESSION" not in tables:
        return []
    cols = _columns(con, "ZWACHATSESSION")
    select = ", ".join(
        [
            _qual("s", "Z_PK", cols, "pk"),
            _qual("s", "ZCONTACTJID", cols, "jid"),
            _qual("s", "ZPARTNERNAME", cols, "partner_name"),
            _qual("s", "ZLASTMESSAGEDATE", cols, "last_message_date"),
            _qual("s", "ZUNREADCOUNT", cols, "unread_count"),
            _qual("s", "ZMESSAGECOUNTER", cols, "message_count"),
            _qual("s", "ZSESSIONTYPE", cols, "session_type"),
            _qual("s", "ZHIDDEN", cols, "hidden"),
            _qual("s", "ZARCHIVED", cols, "archived"),
            _qual("s", "ZREMOVED", cols, "removed"),
            _qual("s", "ZGROUPINFO", cols, "group_info"),
            _qual("s", "ZLASTMESSAGETEXT", cols, "last_message_text"),
        ]
    )
    rows = con.execute(f"SELECT {select} FROM ZWACHATSESSION s").fetchall()
    contact_names = _contact_name_map(con, tables)
    chats: list[dict[str, Any]] = []
    for r in rows:
        d = _row_dict(r)
        jid = d.get("jid")
        partner = (d.get("partner_name") or "").strip() or None
        if not partner and jid:
            partner = contact_names.get(jid)
        chats.append(
            {
                "pk": d.get("pk"),
                "jid": jid,
                "partner_name": partner or jid,
                "last_message_date": cocoa_to_iso(d.get("last_message_date")),
                "_last_raw": d.get("last_message_date") or 0,
                "unread_count": int(d.get("unread_count") or 0),
                "message_count": int(d.get("message_count") or 0),
                "kind": _session_kind(d.get("session_type"), jid, d.get("group_info")),
                "hidden": bool(d.get("hidden")),
                "archived": bool(d.get("archived")),
                "removed": bool(d.get("removed")),
                "last_message_text": d.get("last_message_text"),
            }
        )
    chats.sort(key=lambda c: float(c["_last_raw"] or 0), reverse=True)
    return chats


def _public_chat(c: dict[str, Any]) -> dict[str, Any]:
    return {
        "partner_name": c.get("partner_name"),
        "jid": c.get("jid"),
        "kind": c.get("kind"),
        "last_message_date": c.get("last_message_date"),
        "unread_count": c.get("unread_count"),
        "message_count": c.get("message_count"),
        "archived": c.get("archived"),
        "hidden": c.get("hidden"),
    }


def _sender_label(
    *,
    is_from_me: bool,
    push_name: str | None,
    member_name: str | None,
    from_jid: str | None,
    contact_names: dict[str, str],
    chat_partner: str | None,
) -> str:
    if is_from_me:
        return "me"
    for candidate in (push_name, member_name):
        if candidate and str(candidate).strip():
            return str(candidate).strip()
    if from_jid and from_jid in contact_names:
        return contact_names[from_jid]
    if chat_partner:
        return chat_partner
    return from_jid or "unknown"


def _message_content(text: Any, type_label: str, media_path: Any, media_title: Any) -> str:
    if isinstance(text, str) and text.strip():
        return text
    if isinstance(media_title, str) and media_title.strip():
        return media_title.strip()
    if isinstance(media_path, str) and media_path.strip():
        return f"[{type_label}: {media_path}]"
    if type_label == "text":
        return ""
    return f"[{type_label}]"


def _load_messages_for_chat(
    con: _ReadOnlyConnection,
    chat_pk: int,
    limit: int,
    contact_names: dict[str, str],
    chat_partner: str | None,
) -> list[dict[str, Any]]:
    tables = _table_names(con)
    if "ZWAMESSAGE" not in tables:
        return []
    mcols = _columns(con, "ZWAMESSAGE")
    gm_cols = _columns(con, "ZWAGROUPMEMBER") if "ZWAGROUPMEMBER" in tables else set()
    mi_cols = _columns(con, "ZWAMEDIAITEM") if "ZWAMEDIAITEM" in tables else set()

    select_parts = [
        _qual("m", "Z_PK", mcols, "pk"),
        _qual("m", "ZTEXT", mcols, "text"),
        _qual("m", "ZMESSAGEDATE", mcols, "message_date"),
        _qual("m", "ZISFROMME", mcols, "is_from_me"),
        _qual("m", "ZFROMJID", mcols, "from_jid"),
        _qual("m", "ZTOJID", mcols, "to_jid"),
        _qual("m", "ZMESSAGETYPE", mcols, "message_type"),
        _qual("m", "ZPUSHNAME", mcols, "push_name"),
        _qual("m", "ZGROUPMEMBER", mcols, "group_member"),
        _qual("m", "ZMEDIAITEM", mcols, "media_item"),
    ]
    joins = ""
    if gm_cols:
        select_parts.append(_qual("gm", "ZCONTACTNAME", gm_cols, "member_name"))
        select_parts.append(_qual("gm", "ZMEMBERJID", gm_cols, "member_jid"))
        joins += " LEFT JOIN ZWAGROUPMEMBER gm ON gm.Z_PK = m.ZGROUPMEMBER"
    else:
        select_parts.append("NULL AS member_name")
        select_parts.append("NULL AS member_jid")
    if mi_cols:
        select_parts.append(_qual("mi", "ZMEDIALOCALPATH", mi_cols, "media_path"))
        select_parts.append(_qual("mi", "ZTITLE", mi_cols, "media_title"))
        joins += " LEFT JOIN ZWAMEDIAITEM mi ON mi.Z_PK = m.ZMEDIAITEM"
    else:
        select_parts.append("NULL AS media_path")
        select_parts.append("NULL AS media_title")

    sql = (
        f"SELECT {', '.join(select_parts)} FROM ZWAMESSAGE m{joins} "
        "WHERE m.ZCHATSESSION = ? "
        "ORDER BY m.ZMESSAGEDATE DESC, m.Z_PK DESC LIMIT ?"
    )
    rows = list(con.execute(sql, (chat_pk, max(1, limit))))
    rows.reverse()  # chronological
    out: list[dict[str, Any]] = []
    for r in rows:
        d = _row_dict(r)
        is_me = bool(d.get("is_from_me"))
        type_label = _message_type_label(d.get("message_type"))
        from_jid = d.get("from_jid") or d.get("member_jid")
        out.append(
            {
                "sender": _sender_label(
                    is_from_me=is_me,
                    push_name=d.get("push_name"),
                    member_name=d.get("member_name"),
                    from_jid=from_jid,
                    contact_names=contact_names,
                    chat_partner=None if is_me else chat_partner,
                ),
                "timestamp": cocoa_to_iso(d.get("message_date")),
                "is_from_me": is_me,
                "text": _message_content(
                    d.get("text"), type_label, d.get("media_path"), d.get("media_title")
                ),
                "message_type": type_label,
                "from_jid": from_jid,
                "to_jid": d.get("to_jid"),
                "media_path": d.get("media_path"),
            }
        )
    return out


def _act_list_chats(con: _ReadOnlyConnection, limit: int) -> str:
    chats = [_public_chat(c) for c in _load_chats(con) if not c.get("removed")]
    return json.dumps(
        {"chat_count": len(chats), "chats": chats[: max(1, limit)]},
        indent=2,
        ensure_ascii=False,
    )


def _act_get_chat_history(
    con: _ReadOnlyConnection,
    chat_jid: str | None,
    contact_name: str | None,
    limit: int,
) -> str:
    if not chat_jid and not contact_name:
        return "error: provide either chat_jid or contact_name"
    chats = _load_chats(con)
    chat = _resolve_chat(chats, chat_jid, contact_name)
    if chat is None:
        return json.dumps(
            {
                "error": "no matching chat found",
                "searched": {"chat_jid": chat_jid, "contact_name": contact_name},
            }
        )
    tables = _table_names(con)
    contact_names = _contact_name_map(con, tables)
    messages = _load_messages_for_chat(
        con,
        int(chat["pk"]),
        max(1, limit),
        contact_names,
        chat.get("partner_name"),
    )
    return json.dumps(
        {
            "chat": _public_chat(chat),
            "message_count_returned": len(messages),
            "message_count_total": chat.get("message_count"),
            "messages": messages,
        },
        indent=2,
        ensure_ascii=False,
    )


def _act_search_messages(con: _ReadOnlyConnection, query: str, limit: int) -> str:
    if not query or not str(query).strip():
        return "error: query is required"
    tables = _table_names(con)
    if "ZWAMESSAGE" not in tables:
        return json.dumps({"query": query, "match_count": 0, "matches": []}, indent=2)
    mcols = _columns(con, "ZWAMESSAGE")
    scols = _columns(con, "ZWACHATSESSION") if "ZWACHATSESSION" in tables else set()
    if "ZTEXT" not in mcols:
        return json.dumps({"query": query, "match_count": 0, "matches": []}, indent=2)

    select_parts = [
        _qual("m", "ZTEXT", mcols, "text"),
        _qual("m", "ZMESSAGEDATE", mcols, "message_date"),
        _qual("m", "ZISFROMME", mcols, "is_from_me"),
        _qual("m", "ZFROMJID", mcols, "from_jid"),
        _qual("m", "ZPUSHNAME", mcols, "push_name"),
        _qual("m", "ZMESSAGETYPE", mcols, "message_type"),
        _qual("s", "ZCONTACTJID", scols, "jid"),
        _qual("s", "ZPARTNERNAME", scols, "partner_name"),
        _qual("s", "ZSESSIONTYPE", scols, "session_type"),
        _qual("s", "ZGROUPINFO", scols, "group_info"),
    ]
    join = " JOIN ZWACHATSESSION s ON s.Z_PK = m.ZCHATSESSION" if scols else ""
    needle = query.strip().lower()
    sql = (
        f"SELECT {', '.join(select_parts)} FROM ZWAMESSAGE m{join} "
        "WHERE m.ZTEXT IS NOT NULL AND INSTR(LOWER(m.ZTEXT), ?) > 0 "
        "ORDER BY m.ZMESSAGEDATE DESC LIMIT ?"
    )
    rows = con.execute(sql, (needle, max(1, limit))).fetchall()
    contact_names = _contact_name_map(con, tables)
    matches = []
    for r in rows:
        d = _row_dict(r)
        is_me = bool(d.get("is_from_me"))
        type_label = _message_type_label(d.get("message_type"))
        matches.append(
            {
                "chat_jid": d.get("jid"),
                "chat_name": d.get("partner_name") or d.get("jid"),
                "kind": _session_kind(d.get("session_type"), d.get("jid"), d.get("group_info")),
                "sender": _sender_label(
                    is_from_me=is_me,
                    push_name=d.get("push_name"),
                    member_name=None,
                    from_jid=d.get("from_jid"),
                    contact_names=contact_names,
                    chat_partner=None if is_me else d.get("partner_name"),
                ),
                "timestamp": cocoa_to_iso(d.get("message_date")),
                "is_from_me": is_me,
                "text": d.get("text") or "",
                "message_type": type_label,
            }
        )
    return json.dumps(
        {"query": query, "match_count": len(matches), "matches": matches},
        indent=2,
        ensure_ascii=False,
    )


def _act_get_status(con: _ReadOnlyConnection, db_path: Path) -> str:
    tables = _table_names(con)
    chat_count = 0
    message_count = 0
    last_raw = None
    if "ZWACHATSESSION" in tables:
        chat_count = con.execute("SELECT COUNT(*) FROM ZWACHATSESSION").fetchone()[0]
    if "ZWAMESSAGE" in tables:
        message_count = con.execute("SELECT COUNT(*) FROM ZWAMESSAGE").fetchone()[0]
        last_raw = con.execute("SELECT MAX(ZMESSAGEDATE) FROM ZWAMESSAGE").fetchone()[0]
    return json.dumps(
        {
            "database_path": str(db_path),
            "snapshot": "copied sqlite+wal+shm to /tmp, opened mode=ro",
            "tables_present": sorted(t for t in tables if t.startswith("ZWA")),
            "total_chats": int(chat_count or 0),
            "total_messages": int(message_count or 0),
            "last_message_date": cocoa_to_iso(last_raw),
        },
        indent=2,
        ensure_ascii=False,
    )


def _with_db(handler):
    db = find_chat_storage()
    if db is None:
        return (
            "error: no local WhatsApp ChatStorage.sqlite found "
            "(looked at ~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared/ "
            "and under ~/Library/Containers/net.whatsapp.WhatsApp/). "
            "Is WhatsApp Desktop installed and signed in on this Mac?"
        )
    try:
        with open_snapshot(db) as con:
            return handler(con, db)
    except FileNotFoundError as exc:
        return f"error: {exc}"
    except sqlite3.Error as exc:
        return f"error: sqlite read failed: {exc}"


def _whatsapp_local(
    action: str,
    chat_jid: str | None = None,
    contact_name: str | None = None,
    query: str | None = None,
    limit: int | None = None,
) -> str:
    """Read local WhatsApp Desktop chats. See module docstring for safety."""
    if action not in _VALID_ACTIONS:
        return (
            f"error: unknown action '{action}'. "
            f"Valid actions: {', '.join(sorted(_VALID_ACTIONS))}"
        )
    try:
        if action == "list_chats":
            return _with_db(lambda con, _db: _act_list_chats(con, limit or 50))
        if action == "get_chat_history":
            return _with_db(
                lambda con, _db: _act_get_chat_history(
                    con, chat_jid, contact_name, limit or 20
                )
            )
        if action == "search_messages":
            return _with_db(lambda con, _db: _act_search_messages(con, query or "", limit or 20))
        if action == "get_status":
            return _with_db(lambda con, db: _act_get_status(con, db))
        return f"error: unhandled action: {action}"
    except Exception as exc:  # noqa: BLE001 — tools return error strings, never raise
        return f"error: {exc}"


register(
    Tool(
        name="whatsapp_local",
        description=(
            "Reads WhatsApp Desktop chats from the local macOS ChatStorage.sqlite "
            "database — entirely offline, no WhatsApp API or credentials. Use for "
            "listing recent chats, reading a conversation's history (by JID or "
            "contact/group name), searching message text across all chats, or "
            "checking that the local WhatsApp database was found. Always copies "
            "the sqlite + WAL files to /tmp and opens them read-only, so WhatsApp "
            "Desktop is never locked or modified. Only sees messages already synced "
            "to this Mac. Actions: list_chats, get_chat_history, search_messages, "
            "get_status."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": (
                        "One of: list_chats, get_chat_history, search_messages, get_status."
                    ),
                },
                "chat_jid": {
                    "type": "string",
                    "description": (
                        "WhatsApp JID of the chat for get_chat_history "
                        "(e.g. '15551234567@s.whatsapp.net' or a group '@g.us' id). "
                        "Takes precedence over contact_name. Use the jid returned by "
                        "list_chats when you have it."
                    ),
                },
                "contact_name": {
                    "type": "string",
                    "description": (
                        "For get_chat_history: contact or group partner name "
                        "(case-insensitive substring / fuzzy match) when chat_jid "
                        "isn't known."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": (
                        "Keyword/phrase to search in message text (search_messages). "
                        "Required for that action."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "Max results. Defaults: 50 for list_chats, 20 for "
                        "get_chat_history and search_messages."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_whatsapp_local,
        # Reads the local macOS WhatsApp ChatStorage.sqlite — Mac-only, not
        # reachable over the shell bridge.
        runs_on="device",
        bridgeable=False,
    )
)

"""macOS Contacts (AddressBook) integration.

Reads the local AddressBook SQLite stores under
`~/Library/Application Support/AddressBook/` — never opens the live files
in place and never writes to Contacts. Each `.abcddb` (plus `-wal`/`-shm`)
is copied into a unique `/tmp` directory and opened read-only, same safety
contract as `whatsapp_local`.

Contact facts can be synced into aanya's long-term memory (the same Postgres
`memories` store `remember` uses) so lookups like "what's meher's number"
answer from memory without re-reading the database every time.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from ..memory import store
from ..memory.embeddings import embed
from .base import Tool
from .registry import register

# Tests point discovery at a fake home; production always uses Path.home().
_HOME_OVERRIDE: Path | None = None
# Tests can redirect the sync-state file; production uses ~/.aanya/.
_STATE_DIR_OVERRIDE: Path | None = None

_ADDRESSBOOK_REL = Path("Library/Application Support/AddressBook")
_SIDECARS = ("", "-wal", "-shm")

_WRITE_HEAD = re.compile(
    r"^\s*(?:INSERT|UPDATE|DELETE|REPLACE|DROP|ALTER|CREATE|VACUUM|PRAGMA|"
    r"ATTACH|DETACH|REINDEX|ANALYZE|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE|"
    r"WITH\s+RECURSIVE)\b",
    re.IGNORECASE,
)
_SELECT_HEAD = re.compile(r"^\s*(?:SELECT|WITH)\b", re.IGNORECASE)

# Apple Contacts Core Data entity type for ABPerson records (verified on this Mac).
_PERSON_ENT = 22

_LABEL_RE = re.compile(r"^_\$!<(.+?)>!\$_$")
_MEMORY_MARKER = "[contacts-sync]"
_DEFAULT_LIMIT = 50
_MAX_LIST = 500

_VALID_ACTIONS = frozenset(
    {
        "get_status",
        "search",
        "list",
        "get_contact",
        "list_organizations",
        "sync_to_memory",
        "update_memory",
        "forget_memory",
    }
)


def _home() -> Path:
    return Path(_HOME_OVERRIDE) if _HOME_OVERRIDE is not None else Path.home()


def _state_dir() -> Path:
    if _STATE_DIR_OVERRIDE is not None:
        d = Path(_STATE_DIR_OVERRIDE)
    else:
        d = Path.home() / ".aanya"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _state_path() -> Path:
    return _state_dir() / "contacts_sync.json"


def _assert_readonly_sql(sql: str) -> None:
    if _WRITE_HEAD.search(sql) or not _SELECT_HEAD.search(sql):
        raise RuntimeError(
            f"refused: only SELECT queries are allowed, got: {sql.strip()[:80]!r}"
        )


class _ReadOnlyConnection:
    def __init__(self, con: sqlite3.Connection) -> None:
        self._con = con

    def execute(self, sql: str, params: tuple | list | dict = ()) -> sqlite3.Cursor:
        _assert_readonly_sql(sql)
        return self._con.execute(sql, params)

    def close(self) -> None:
        self._con.close()


def _clean_label(raw: str | None) -> str:
    if not raw:
        return ""
    m = _LABEL_RE.match(raw.strip())
    if m:
        return m.group(1).strip().lower()
    return raw.strip().lower()


def _display_name(first: str | None, last: str | None, org: str | None, nick: str | None = None) -> str:
    parts = [p for p in ((first or "").strip(), (last or "").strip()) if p]
    name = " ".join(parts)
    if name:
        return name
    if (nick or "").strip():
        return nick.strip()
    if (org or "").strip():
        return org.strip()
    return "(unnamed)"


def _owner_name() -> str:
    # Prefer macOS RealName; fall back to home directory basename.
    try:
        import subprocess

        out = subprocess.run(
            ["dscl", ".", "-read", str(_home()), "RealName"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if out.returncode == 0 and out.stdout:
            lines = [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
            # dscl prints "RealName:" then the value on the next line (or same).
            for i, ln in enumerate(lines):
                if ln.startswith("RealName:"):
                    rest = ln[len("RealName:") :].strip()
                    if rest:
                        return rest.split()[0]
                    if i + 1 < len(lines):
                        return lines[i + 1].split()[0]
    except Exception:
        pass
    return _home().name.split()[0].capitalize() or "User"


def find_abcddb_paths(root: Path | None = None) -> list[Path]:
    """Locate every AddressBook-v22.abcddb under the AddressBook tree."""
    base = root if root is not None else _home() / _ADDRESSBOOK_REL
    if not base.is_dir():
        return []
    found: list[Path] = []
    # Prefer Sources/* first (real per-contact data), then any top-level file.
    sources = base / "Sources"
    if sources.is_dir():
        for p in sorted(sources.rglob("*.abcddb")):
            if p.name.endswith("-wal") or p.name.endswith("-shm"):
                continue
            found.append(p)
    top = base / "AddressBook-v22.abcddb"
    if top.is_file() and top not in found:
        found.append(top)
    # Any other .abcddb at the top level
    for p in sorted(base.glob("*.abcddb")):
        if p not in found:
            found.append(p)
    return found


def _copy_db(src: Path, dest_dir: Path) -> Path:
    dest = dest_dir / src.name
    for suffix in _SIDECARS:
        side = Path(str(src) + suffix)
        if side.is_file():
            shutil.copy2(side, Path(str(dest) + suffix))
    return dest


@contextmanager
def _open_copied(src: Path) -> Iterator[_ReadOnlyConnection]:
    tmp = Path(tempfile.mkdtemp(prefix="aanya_contacts_"))
    try:
        copied = _copy_db(src, tmp)
        uri = f"file:{copied}?mode=ro"
        raw = sqlite3.connect(uri, uri=True)
        raw.row_factory = sqlite3.Row
        con = _ReadOnlyConnection(raw)
        try:
            yield con
        finally:
            con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _safe_query(con: _ReadOnlyConnection, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    try:
        return list(con.execute(sql, params).fetchall())
    except sqlite3.Error:
        return []


def _load_phones(con: _ReadOnlyConnection, owner_pk: int) -> list[dict[str, str]]:
    rows = _safe_query(
        con,
        "SELECT ZFULLNUMBER, ZLABEL, ZISPRIMARY, ZORDERINGINDEX "
        "FROM ZABCDPHONENUMBER WHERE ZOWNER = ? "
        "ORDER BY COALESCE(ZISPRIMARY, 0) DESC, COALESCE(ZORDERINGINDEX, 0), Z_PK",
        (owner_pk,),
    )
    out: list[dict[str, str]] = []
    for r in rows:
        num = (r["ZFULLNUMBER"] or "").strip()
        if not num:
            continue
        out.append({"number": num, "label": _clean_label(r["ZLABEL"])})
    return out


def _load_emails(con: _ReadOnlyConnection, owner_pk: int) -> list[dict[str, str]]:
    rows = _safe_query(
        con,
        "SELECT ZADDRESS, ZLABEL, ZISPRIMARY, ZORDERINGINDEX "
        "FROM ZABCDEMAILADDRESS WHERE ZOWNER = ? "
        "ORDER BY COALESCE(ZISPRIMARY, 0) DESC, COALESCE(ZORDERINGINDEX, 0), Z_PK",
        (owner_pk,),
    )
    out: list[dict[str, str]] = []
    for r in rows:
        addr = (r["ZADDRESS"] or "").strip()
        if not addr:
            continue
        out.append({"address": addr, "label": _clean_label(r["ZLABEL"])})
    return out


def _load_addresses(con: _ReadOnlyConnection, owner_pk: int) -> list[dict[str, str]]:
    rows = _safe_query(
        con,
        "SELECT ZSTREET, ZCITY, ZSTATE, ZZIPCODE, ZCOUNTRYNAME, ZCOUNTRYCODE, "
        "ZREGION, ZSUBLOCALITY, ZLABEL "
        "FROM ZABCDPOSTALADDRESS WHERE ZOWNER = ? "
        "ORDER BY COALESCE(ZISPRIMARY, 0) DESC, COALESCE(ZORDERINGINDEX, 0), Z_PK",
        (owner_pk,),
    )
    out: list[dict[str, str]] = []
    for r in rows:
        parts = [
            (r["ZSTREET"] or "").strip(),
            (r["ZSUBLOCALITY"] or "").strip(),
            (r["ZCITY"] or "").strip(),
            (r["ZSTATE"] or r["ZREGION"] or "").strip(),
            (r["ZZIPCODE"] or "").strip(),
            (r["ZCOUNTRYNAME"] or r["ZCOUNTRYCODE"] or "").strip(),
        ]
        line = ", ".join(p for p in parts if p)
        if not line:
            continue
        out.append({"address": line, "label": _clean_label(r["ZLABEL"])})
    return out


def _load_note(con: _ReadOnlyConnection, owner_pk: int, note_fk: Any) -> str:
    if note_fk not in (None, 0):
        rows = _safe_query(
            con, "SELECT ZTEXT FROM ZABCDNOTE WHERE Z_PK = ?", (int(note_fk),)
        )
        if rows and rows[0]["ZTEXT"]:
            return str(rows[0]["ZTEXT"]).strip()
    rows = _safe_query(
        con,
        "SELECT ZTEXT FROM ZABCDNOTE WHERE ZCONTACT = ? AND ZTEXT IS NOT NULL "
        "ORDER BY Z_PK LIMIT 1",
        (owner_pk,),
    )
    if rows and rows[0]["ZTEXT"]:
        return str(rows[0]["ZTEXT"]).strip()
    return ""


def _row_get(row: sqlite3.Row, key: str, default: Any = None) -> Any:
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def _row_to_contact(con: _ReadOnlyConnection, row: sqlite3.Row, store_path: str) -> dict[str, Any] | None:
    first = _row_get(row, "ZFIRSTNAME")
    last = _row_get(row, "ZLASTNAME")
    org = _row_get(row, "ZORGANIZATION")
    nick = _row_get(row, "ZNICKNAME")
    # Skip empty shell records (groups/containers often have no name fields).
    if not any((first, last, org, nick)):
        return None
    unique = (_row_get(row, "ZUNIQUEID") or "").strip()
    if not unique:
        unique = f"pk:{row['Z_PK']}:{store_path}"
    mod = _row_get(row, "ZMODIFICATIONDATE")
    pk = int(row["Z_PK"])
    note_fk = _row_get(row, "ZNOTE")
    phones = _load_phones(con, pk)
    emails = _load_emails(con, pk)
    addresses = _load_addresses(con, pk)
    note = _load_note(con, pk, note_fk)
    job = (_row_get(row, "ZJOBTITLE") or "").strip()
    dept = (_row_get(row, "ZDEPARTMENT") or "").strip()
    return {
        "unique_id": unique,
        "pk": pk,
        "store": store_path,
        "first_name": (first or "").strip(),
        "last_name": (last or "").strip(),
        "nickname": (nick or "").strip(),
        "organization": (org or "").strip(),
        "job_title": job,
        "department": dept,
        "name": _display_name(first, last, org, nick),
        "phones": phones,
        "emails": emails,
        "addresses": addresses,
        "note": note,
        "modification_date": float(mod) if mod is not None else 0.0,
        "fingerprint": f"{unique}|{mod if mod is not None else 0}",
    }


def _read_people_from_db(src: Path) -> list[dict[str, Any]]:
    contacts: list[dict[str, Any]] = []
    store_label = str(src)
    with _open_copied(src) as con:
        # Prefer filtering to ABPerson entity when the column exists; fall back
        # to any row with a name field.
        rows = _safe_query(
            con,
            "SELECT * FROM ZABCDRECORD WHERE Z_ENT = ? "
            "AND (ZFIRSTNAME IS NOT NULL OR ZLASTNAME IS NOT NULL "
            "OR ZORGANIZATION IS NOT NULL OR ZNICKNAME IS NOT NULL)",
            (_PERSON_ENT,),
        )
        if not rows:
            rows = _safe_query(
                con,
                "SELECT * FROM ZABCDRECORD WHERE "
                "ZFIRSTNAME IS NOT NULL OR ZLASTNAME IS NOT NULL "
                "OR ZORGANIZATION IS NOT NULL OR ZNICKNAME IS NOT NULL",
            )
        for row in rows:
            c = _row_to_contact(con, row, store_label)
            if c:
                contacts.append(c)
    return contacts


def load_all_contacts(root: Path | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (deduped_contacts, store_summaries).

    Dedupes by unique_id across multiple .abcddb sources, keeping the record
    with the latest modification_date (and merging phones/emails if needed).
    """
    paths = find_abcddb_paths(root)
    store_summaries: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}

    for path in paths:
        try:
            people = _read_people_from_db(path)
        except Exception as exc:
            store_summaries.append(
                {
                    "path": str(path),
                    "error": str(exc),
                    "contacts": 0,
                    "with_phone": 0,
                }
            )
            continue
        with_phone = sum(1 for p in people if p["phones"])
        store_summaries.append(
            {
                "path": str(path),
                "contacts": len(people),
                "with_phone": with_phone,
            }
        )
        for p in people:
            uid = p["unique_id"]
            existing = by_id.get(uid)
            if existing is None:
                by_id[uid] = p
                continue
            # Keep newer; merge phone/email lists.
            if p["modification_date"] >= existing["modification_date"]:
                newer, older = p, existing
            else:
                newer, older = existing, p
            seen_phones = {ph["number"] for ph in newer["phones"]}
            for ph in older["phones"]:
                if ph["number"] not in seen_phones:
                    newer["phones"].append(ph)
                    seen_phones.add(ph["number"])
            seen_emails = {e["address"].lower() for e in newer["emails"]}
            for em in older["emails"]:
                if em["address"].lower() not in seen_emails:
                    newer["emails"].append(em)
                    seen_emails.add(em["address"].lower())
            by_id[uid] = newer

    contacts = sorted(by_id.values(), key=lambda c: c["name"].lower())
    return contacts, store_summaries


def _primary_phone(c: dict[str, Any]) -> str:
    if not c["phones"]:
        return ""
    return c["phones"][0]["number"]


def _primary_email(c: dict[str, Any]) -> str:
    if not c["emails"]:
        return ""
    return c["emails"][0]["address"]


def _format_phone_bits(c: dict[str, Any]) -> str:
    if not c["phones"]:
        return "(no phone)"
    bits = []
    for ph in c["phones"]:
        if ph["label"]:
            bits.append(f"{ph['number']} ({ph['label']})")
        else:
            bits.append(ph["number"])
    return ", ".join(bits)


def _format_contact_line(c: dict[str, Any]) -> str:
    phone = _format_phone_bits(c)
    org = c["organization"]
    email = _primary_email(c)
    parts = [c["name"], "—", phone]
    extras = []
    if org:
        extras.append(org)
    if email:
        extras.append(email)
    if extras:
        parts.append("·")
        parts.append(" · ".join(extras))
    return " ".join(parts)


def _format_contact_detail(c: dict[str, Any]) -> str:
    lines = [c["name"]]
    if c["organization"]:
        lines.append(f"  organization: {c['organization']}")
    if c["job_title"]:
        lines.append(f"  job title: {c['job_title']}")
    if c["department"]:
        lines.append(f"  department: {c['department']}")
    if c["nickname"]:
        lines.append(f"  nickname: {c['nickname']}")
    if c["phones"]:
        for ph in c["phones"]:
            label = f" ({ph['label']})" if ph["label"] else ""
            lines.append(f"  phone{label}: {ph['number']}")
    else:
        lines.append("  phone: (none)")
    if c["emails"]:
        for em in c["emails"]:
            label = f" ({em['label']})" if em["label"] else ""
            lines.append(f"  email{label}: {em['address']}")
    if c["addresses"]:
        for ad in c["addresses"]:
            label = f" ({ad['label']})" if ad["label"] else ""
            lines.append(f"  address{label}: {ad['address']}")
    if c["note"]:
        lines.append(f"  note: {c['note']}")
    lines.append(f"  id: {c['unique_id']}")
    return "\n".join(lines)


def _matches_query(c: dict[str, Any], query: str) -> bool:
    q = query.strip().lower()
    if not q:
        return True
    haystacks = [
        c["name"],
        c["first_name"],
        c["last_name"],
        c["nickname"],
        c["organization"],
        c["job_title"],
        c["department"],
        c["note"],
    ]
    for ph in c["phones"]:
        haystacks.append(ph["number"])
        haystacks.append(ph["number"].replace(" ", "").replace("-", ""))
    for em in c["emails"]:
        haystacks.append(em["address"])
    blob = " ".join(h for h in haystacks if h).lower()
    # All whitespace-separated tokens must appear (so "zentra people" still matches "zentra").
    tokens = [t for t in re.split(r"\s+", q) if t and t not in {"the", "a", "an", "from", "in", "people", "who", "do", "i", "know"}]
    if not tokens:
        tokens = [q]
    return all(t in blob for t in tokens)


def _filter_org(c: dict[str, Any], organization: str | None) -> bool:
    if not organization:
        return True
    needle = organization.strip().lower()
    if not needle:
        return True
    # Organization field OR name containing the company (Bistro contacts often
    # bake the company into the first name rather than ZORGANIZATION).
    org = (c["organization"] or "").lower()
    name = (c["name"] or "").lower()
    dept = (c["department"] or "").lower()
    return needle in org or needle in name or needle in dept


def _load_sync_state() -> dict[str, Any]:
    path = _state_path()
    if not path.is_file():
        return {"last_sync_at": None, "contacts": {}}
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            return {"last_sync_at": None, "contacts": {}}
        data.setdefault("contacts", {})
        data.setdefault("last_sync_at", None)
        return data
    except Exception:
        return {"last_sync_at": None, "contacts": {}}


def _save_sync_state(state: dict[str, Any]) -> None:
    path = _state_path()
    path.write_text(json.dumps(state, indent=2, sort_keys=True))


def _memory_text(c: dict[str, Any], owner: str) -> str:
    phone_bit = _format_phone_bits(c)
    org_bit = f", org {c['organization']}" if c["organization"] else ""
    email_bit = f", email {_primary_email(c)}" if _primary_email(c) else ""
    return (
        f"Contact in {owner}'s address book: {c['name']} — phone {phone_bit}"
        f"{org_bit}{email_bit}. "
        f"{_MEMORY_MARKER} id={c['unique_id']} fp={c['fingerprint']}"
    )


def _act_get_status(contacts: list[dict[str, Any]], stores: list[dict[str, Any]]) -> str:
    with_phone = sum(1 for c in contacts if c["phones"])
    state = _load_sync_state()
    last = state.get("last_sync_at")
    synced_n = len(state.get("contacts") or {})
    lines = [
        f"AddressBook stores: {len(stores)}",
    ]
    for s in stores:
        if s.get("error"):
            lines.append(f"  - {s['path']}: error: {s['error']}")
        else:
            lines.append(
                f"  - {s['path']}: {s['contacts']} contacts "
                f"({s['with_phone']} with phone)"
            )
    lines.append(f"Total unique contacts: {len(contacts)}")
    lines.append(f"With phone numbers: {with_phone}")
    if last:
        lines.append(f"Memory sync: yes — last ran {last} ({synced_n} entries tracked)")
    else:
        lines.append("Memory sync: none yet (run sync_to_memory to populate)")
    return "\n".join(lines)


def _act_search(
    contacts: list[dict[str, Any]],
    query: str | None,
    organization: str | None,
    limit: int,
) -> str:
    q = (query or "").strip()
    if not q and not organization:
        sample = contacts[: min(5, len(contacts))]
        lines = [
            f"{len(contacts)} contacts total "
            f"({sum(1 for c in contacts if c['phones'])} with phone). Sample:"
        ]
        lines.extend(_format_contact_line(c) for c in sample)
        return "\n".join(lines)

    matched = [
        c
        for c in contacts
        if _matches_query(c, q or "") and _filter_org(c, organization)
    ]
    if not matched:
        tip = q or organization or ""
        return f"No contacts matching {tip!r}."
    matched = matched[:limit]
    header = f"{len(matched)} match(es)" + (f" for {q!r}" if q else "")
    if organization:
        header += f" (org/filter {organization!r})"
    lines = [header + ":"]
    lines.extend(_format_contact_line(c) for c in matched)
    return "\n".join(lines)


def _act_list(
    contacts: list[dict[str, Any]],
    organization: str | None,
    limit: int,
) -> str:
    filtered = [c for c in contacts if _filter_org(c, organization)]
    if not filtered:
        if organization:
            return f"No contacts matching organization/filter {organization!r}."
        return "No contacts found."
    shown = filtered[:limit]
    header = f"{len(filtered)} contact(s)"
    if organization:
        header += f" matching {organization!r}"
    if len(shown) < len(filtered):
        header += f" (showing {len(shown)})"
    lines = [header + ":"]
    for c in shown:
        phone = _primary_phone(c) or "(no phone)"
        label = c["phones"][0]["label"] if c["phones"] and c["phones"][0]["label"] else ""
        phone_s = f"{phone} ({label})" if label else phone
        email = _primary_email(c)
        org = c["organization"]
        bit = f"{c['name']} — {phone_s}"
        extras = [x for x in (org, email) if x]
        if extras:
            bit += " · " + " · ".join(extras)
        lines.append(bit)
    return "\n".join(lines)


def _act_get_contact(contacts: list[dict[str, Any]], query: str | None) -> str:
    q = (query or "").strip()
    if not q:
        return "error: get_contact requires query (a name or unique id)"
    # Exact unique_id first
    for c in contacts:
        if c["unique_id"] == q:
            return _format_contact_detail(c)
    matched = [c for c in contacts if _matches_query(c, q)]
    if not matched:
        return f"No contact matching {q!r}."
    # Prefer exact name match
    exact = [c for c in matched if c["name"].lower() == q.lower()]
    chosen = exact[0] if exact else matched[0]
    if len(matched) > 1 and not exact:
        others = ", ".join(c["name"] for c in matched[1:6])
        extra = f"\n(also matched: {others})" if others else ""
        return _format_contact_detail(chosen) + extra
    return _format_contact_detail(chosen)


def _act_list_organizations(contacts: list[dict[str, Any]]) -> str:
    # Count both explicit ZORGANIZATION and distinctive name tokens that look
    # like company tags (e.g. "Anita Bistro" → Bistro appears in names).
    org_counts: dict[str, int] = {}
    for c in contacts:
        org = (c["organization"] or "").strip()
        if org:
            org_counts[org] = org_counts.get(org, 0) + 1
    if not org_counts:
        return (
            "No organization/company fields set on contacts. "
            "Try search with a company name (e.g. Bistro, ZENTRA) — it also "
            "matches names and notes."
        )
    lines = [f"{len(org_counts)} organization(s):"]
    for name, n in sorted(org_counts.items(), key=lambda kv: (-kv[1], kv[0].lower())):
        lines.append(f"  {name} ({n})")
    return "\n".join(lines)


def _sync_contacts(
    contacts: list[dict[str, Any]],
    cancel_event: threading.Event | None = None,
) -> str:
    owner = _owner_name()
    state = _load_sync_state()
    tracked: dict[str, Any] = dict(state.get("contacts") or {})
    new_n = updated_n = unchanged_n = failed_n = 0
    seen_ids: set[str] = set()

    for c in contacts:
        if cancel_event is not None and cancel_event.is_set():
            return "(cancelled)"
        uid = c["unique_id"]
        seen_ids.add(uid)
        fp = c["fingerprint"]
        prev = tracked.get(uid) or {}
        if prev.get("fingerprint") == fp and prev.get("memory_id"):
            unchanged_n += 1
            continue
        text = _memory_text(c, owner)
        emb = embed(text)
        if emb is None:
            failed_n += 1
            continue
        mem_id = prev.get("memory_id")
        if mem_id:
            ok = store.update_memory(int(mem_id), text, emb)
            if not ok:
                mem_id = store.insert_memory("user", text, emb, confidence=1.0)
                if mem_id is None:
                    failed_n += 1
                    continue
                updated_n += 1
            else:
                updated_n += 1
        else:
            mem_id = store.insert_memory("user", text, emb, confidence=1.0)
            if mem_id is None:
                failed_n += 1
                continue
            new_n += 1
        # Best-effort entity link so "meher" resolves via the entity graph.
        try:
            eid = store.get_or_create_entity(c["name"])
            if eid is not None and mem_id is not None:
                store.link_memory_entity(int(mem_id), eid)
                if c["organization"]:
                    oid = store.get_or_create_entity(c["organization"])
                    if oid is not None:
                        store.link_memory_entity(int(mem_id), oid)
        except Exception:
            pass
        tracked[uid] = {
            "fingerprint": fp,
            "memory_id": int(mem_id),
            "name": c["name"],
        }

    # Keep tracker entries for contacts still present; retain orphaned ids so
    # forget_memory can still delete their memory rows later.
    kept = {uid: tracked[uid] for uid in seen_ids if uid in tracked}
    for uid, info in tracked.items():
        if uid not in kept:
            kept[uid] = info
    state["contacts"] = kept
    state["last_sync_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state["owner"] = owner
    _save_sync_state(state)

    parts = [
        f"Synced {len(contacts)} contacts "
        f"({new_n} new, {updated_n} updated, {unchanged_n} unchanged)"
    ]
    if failed_n:
        parts.append(
            f"{failed_n} failed (embeddings unavailable or memory store unreachable)"
        )
    return ". ".join(parts) + "."


def _forget_synced() -> str:
    state = _load_sync_state()
    tracked = state.get("contacts") or {}
    deleted = 0
    for info in tracked.values():
        mid = info.get("memory_id")
        if mid is None:
            continue
        try:
            if store.delete_memory(int(mid)):
                deleted += 1
        except Exception:
            continue
    # Also sweep any leftover memories carrying the marker (in case state drifted).
    try:
        for m in store.all_memories():
            content = m.get("content") or ""
            if _MEMORY_MARKER in content:
                if store.delete_memory(int(m["id"])):
                    deleted += 1
    except Exception:
        pass
    _save_sync_state({"last_sync_at": None, "contacts": {}})
    return f"Removed {deleted} synced contact memor(ies). Memory sync cleared."


def _contacts_integration(
    action: str,
    query: str | None = None,
    organization: str | None = None,
    limit: int | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    try:
        action = (action or "").strip().lower()
        if action not in _VALID_ACTIONS:
            return (
                "error: unknown action "
                f"{action!r}; choose one of: "
                + ", ".join(sorted(_VALID_ACTIONS))
            )

        lim = _DEFAULT_LIMIT if limit is None else int(limit)
        lim = max(1, min(lim, _MAX_LIST))

        ab_root = _home() / _ADDRESSBOOK_REL
        if action == "forget_memory":
            return _forget_synced()

        if not ab_root.is_dir() and action not in {"forget_memory"}:
            return (
                f"error: AddressBook directory not found at {ab_root}. "
                "Is Contacts set up on this Mac?"
            )

        contacts, stores = load_all_contacts()
        if not contacts and action not in {"get_status", "forget_memory"}:
            # Still allow get_status to report empty/missing stores.
            if not stores:
                return f"error: no .abcddb stores found under {ab_root}"

        if action == "get_status":
            return _act_get_status(contacts, stores)
        if action == "search":
            return _act_search(contacts, query, organization, lim)
        if action == "list":
            return _act_list(contacts, organization, lim)
        if action == "get_contact":
            return _act_get_contact(contacts, query)
        if action == "list_organizations":
            return _act_list_organizations(contacts)
        if action in {"sync_to_memory", "update_memory"}:
            if not contacts:
                return "No contacts to sync."
            return _sync_contacts(contacts, cancel_event=cancel_event)
        return f"error: unhandled action {action!r}"
    except Exception as exc:
        return f"error: {exc}"


register(
    Tool(
        name="contacts_integration",
        description=(
            "macOS Contacts integration: read, search, and sync the user's Contacts app data "
            "(names, phone numbers, emails, organizations, notes) from the local AddressBook "
            "database, and sync/update it into aanya's long-term memory so contact lookups work "
            "instantly without re-reading the database every time. Use for anything about the "
            "user's contacts — \"what's meher's number\", \"find the ZENTRA people\", \"who do I know "
            "from Bistro\", \"sync my contacts to memory\", \"update what you remember about my "
            "contacts\"."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": sorted(_VALID_ACTIONS),
                    "description": (
                        "get_status: AddressBook stores + contact counts + memory-sync state. "
                        "search: find contacts by name/org/phone/email (query); optional "
                        "organization filter. "
                        "list: list contacts (optional organization filter, limit). "
                        "get_contact: full detail for one person (query = name or unique id). "
                        "list_organizations: distinct company/organization values on file. "
                        "sync_to_memory: write every contact into long-term memory (idempotent). "
                        "update_memory: same as sync_to_memory — refresh only what changed. "
                        "forget_memory: remove previously synced contact memories."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": (
                        "Search string or contact name/id. Required for get_contact; "
                        "used by search (name, org, phone substring, email)."
                    ),
                },
                "organization": {
                    "type": "string",
                    "description": (
                        "Optional company/organization filter for search/list "
                        "(also matches names that include the company, e.g. Bistro)."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        f"Max contacts to return for search/list "
                        f"(default {_DEFAULT_LIMIT}, max {_MAX_LIST})."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_contacts_integration,
        # sync_to_memory / update_memory / forget_memory are read-modify-write
        # on shared memory + the sync-state file.
        parallel_safe=False,
        # Local macOS AddressBook — Mac-only, not reachable over the shell bridge.
        runs_on="device",
        bridgeable=False,
    )
)

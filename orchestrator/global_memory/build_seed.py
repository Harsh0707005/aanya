"""Build seed.json for the global memory from the reviewed merge files.

    python -m orchestrator.global_memory.build_seed [REVIEW_DIR]

REVIEW_DIR defaults to ~/.aanya/global_memory_review and must hold the four
reviewed lists (MERGED_behaviour.md, MERGED_tools.md, MERGED_sites_apps.md,
MERGED_recipes.md), plus an optional fifth, MERGED_knowledge.md (general
knowledge the owner explained: how technologies and workflows behave). Only
confident items are kept:

  behaviour  status new/partly (a rule already in the system prompt adds
             nothing), not part of a flagged conflict, seen at least twice
  tools      checked "still true" against the current code
  sites      every fact except those marked fragile (CSS selectors and other
             fast-changing UI details)
  recipes    every recipe (the dropped section is skipped)
  knowledge  every item outside the stats/dropped sections (already reviewed)

Each item gets a stable id (hash of kind + key + text), so re-running the
builder after an edit replaces just the changed items.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

SEED_PATH = Path(__file__).with_name("seed.json")
_DEFAULT_REVIEW = Path.home() / ".aanya" / "global_memory_review"

_SEEN = re.compile(r"\bseen\s*~?(\d+)", re.I)
_TRAILING_PAREN = re.compile(r"\s*\((?:L0|L1|W|L)[^()]*\)\s*$")


def _id(kind: str, key: str, text: str) -> str:
    return hashlib.sha1(f"{kind}\x00{key}\x00{text}".encode()).hexdigest()[:16]


def _seen(s: str) -> int:
    m = _SEEN.search(s)
    return int(m.group(1)) if m else 1


def _item(kind, category, key, text, weight):
    text = " ".join(text.split())
    return {"id": _id(kind, key or "", text), "kind": kind, "category": category,
            "key": key or "", "text": text, "weight": int(weight)}


def behaviour(path: Path) -> list[dict]:
    out, cat = [], ""
    for line in path.read_text().splitlines():
        if line.startswith("## "):
            cat = line[3:].strip().lower()
            continue
        if line.startswith("### "):
            continue
        if cat in ("totals", "conflicts") or cat.startswith("dropped"):
            continue
        if not line.startswith("- ") or "|" not in line:
            continue
        parts = [p.strip() for p in line[2:].split("|")]
        if len(parts) < 4:
            continue
        text, kind, status = parts[0], parts[1].lower(), parts[2].lower()
        if "see conflicts" in line.lower():
            continue
        if not (status.startswith("new") or status.startswith("partly")):
            continue
        seen = _seen(line)
        if seen < 2:
            continue
        kind = "preference" if kind.startswith("preference") else "rule"
        if cat == "other":  # public site / file facts gathered under "other"
            kind = "fact"
        out.append(_item(kind, cat, "", text, seen))
    return out


def tools(path: Path) -> list[dict]:
    out, group, skip = [], "", False
    for line in path.read_text().splitlines():
        if line.startswith("## "):
            skip = "outdated" in line.lower()
            continue
        if line.startswith("### "):
            group = line[4:].strip()
            continue
        if skip or not line.startswith("- ") or "|" not in line:
            continue
        parts = [p.strip() for p in line[2:].split("|")]
        if len(parts) < 2 or not parts[1].lower().startswith("still true"):
            continue
        if "see conflicts" in line.lower():
            continue
        text = parts[0]
        key = text.split(":", 1)[0].strip() if ":" in text else group
        out.append(_item("tool", group, key, text, _seen(line)))
    return out


def sites(path: Path) -> list[dict]:
    out, host = [], ""
    for line in path.read_text().splitlines():
        if line.startswith("## "):
            head = line[3:].strip()
            if head.lower().startswith(("totals", "dropped")):
                host = ""
                continue
            host = re.sub(r"\s+[—-]\s+\d+\s*$", "", head).strip()
            continue
        if not host or not line.startswith("- "):
            continue
        body = line[2:]
        m = re.match(r"(?:\*\*)?([^—]{0,120}?)(?:\*\*)?\s+—\s+(.*)$", body)
        tags, text = (m.group(1), m.group(2)) if m else ("", body)
        if "fragile" in tags.lower():
            continue
        if "structural" not in tags.lower() and "free-text" not in tags.lower():
            # "host — tags: fact" form inside the one-fact-per-host section
            m2 = re.match(r"(.*?)\s+—\s+(structural|free-text)[^:]*:\s*(.*)$", body)
            if m2:
                if "fragile" in body[: body.find(":")].lower():
                    continue
                text = f"{m2.group(1)}: {m2.group(3)}"
        seen_m = re.search(r";\s*(\d+)\)\s*$", text)
        weight = int(seen_m.group(1)) if seen_m else 1
        text = _TRAILING_PAREN.sub("", text).strip()
        if text:
            out.append(_item("site", "sites", host, text, weight))
    return out


def recipes(path: Path) -> list[dict]:
    out, cat, cur = [], "", None
    lines = path.read_text().splitlines()

    def flush():
        if cur:
            text = _TRAILING_PAREN.sub("", " ".join(cur["lines"])).strip()
            out.append(_item("recipe", cur["cat"], "", text, cur["weight"]))

    for line in lines:
        if line.startswith("## "):
            flush(); cur = None
            cat = line[3:].strip().lower()
            continue
        if line.startswith("### "):
            flush(); cur = None
            cat = line[4:].strip().lower()
            continue
        if cat.startswith("dropped"):
            continue
        if re.match(r"^\d+\.\s", line):
            flush()
            m = re.search(r";\s*(\d+)\)\s*$", line)
            cur = {"cat": cat, "lines": [re.sub(r"^\d+\.\s*", "", line)], "weight": 1}
            continue
        if cur and line.startswith("   "):
            m = re.search(r";\s*(\d+)\)\s*$", line.strip())
            if m:
                cur["weight"] = int(m.group(1))
            cur["lines"].append(line.strip())
            continue
        if cur and line.startswith("- ") and cat.startswith("shorter"):
            flush(); cur = None
        if cat.startswith("shorter") and line.startswith("- "):
            text = _TRAILING_PAREN.sub("", line[2:]).strip()
            out.append(_item("recipe", cat, "", text, 1))
    flush()
    return out


def knowledge(path: Path) -> list[dict]:
    """``## <category>`` then ``- <text> | seen N | ev: …`` lines."""
    out, cat = [], ""
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        if line.startswith("## "):
            cat = line[3:].strip().lower()
            continue
        if not cat or cat.startswith(("stats", "dropped", "totals")) or not line.startswith("- "):
            continue
        text = line[2:].split(" | ")[0].strip()
        if text:
            out.append(_item("fact", cat, "", text, _seen(line)))
    return out


# Facts outside the behaviour list that take one side of a conflict the
# review left open (tab re-selection by URL, the React native setter,
# browser_wait_for reliability, captcha solving, whose browser holds the
# login, files vs inline output). Kept out until that conflict is decided.
_CONFLICTED = [re.compile(p, re.I) for p in (
    r"location\.href", r"re-select (it|your own tab) by URL", r"native (value )?setter",
    r"browser_wait_for` on text is unreliable", r"captcha", r"automation profile",
    r"signed in only in the user's everyday browser", r"deliver long outputs as files",
)]


def _conflicted(text: str) -> bool:
    return any(p.search(text) for p in _CONFLICTED)


# Tools that no longer exist (replaced by Composio). Facts about them would
# only ever be filtered out at runtime, so they are not shipped.
_REMOVED_TOOLS = re.compile(
    r"\b(google|outlook|notion|trello|github|render)_integration\b|\bgmail_imap\b"
)


def build(review_dir: Path) -> dict:
    items = (behaviour(review_dir / "MERGED_behaviour.md") + tools(review_dir / "MERGED_tools.md")
             + sites(review_dir / "MERGED_sites_apps.md") + recipes(review_dir / "MERGED_recipes.md")
             + knowledge(review_dir / "MERGED_knowledge.md"))
    seen, unique = set(), []
    for it in items:
        if _conflicted(it["text"]) or _REMOVED_TOOLS.search(it["text"]):
            continue
        if it["id"] not in seen:
            seen.add(it["id"])
            unique.append(it)
    return {"version": 1, "items": unique}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    review = Path(args[0]).expanduser() if args else _DEFAULT_REVIEW
    seed = build(review)
    SEED_PATH.write_text(json.dumps(seed, indent=1, ensure_ascii=False) + "\n")
    counts: dict[str, int] = {}
    for it in seed["items"]:
        counts[it["kind"]] = counts.get(it["kind"], 0) + 1
    print(f"wrote {SEED_PATH}: {len(seed['items'])} items {counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

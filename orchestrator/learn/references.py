"""Learn-time references: material the user TELLS aanya to consult while
teaching, not a step to repeat on every run.

When someone teaching by demonstration says "to understand this better, refer
to the file at X" or "check the codebase in Y", that file/dir/URL is context
for FORMING the lesson — it should be read once, during post-processing, and
folded into what aanya understands, then never touched again when the learned
flow actually runs. This module finds those referrals in the narration and
reads them (bounded, text-only, best-effort). It deliberately does NOT treat
every URL the demo visited as a reference — only a target the user pointed at
with a referral phrase ("refer/check/see/look at/read/consult ...").
"""
from __future__ import annotations

import os
import re
from pathlib import Path

# A sentence counts as a referral only if it carries one of these cues AND a
# path/URL target. "go to the attendance page" is the demo; "refer to the file
# at ~/x" is a reference.
_CUE_RE = re.compile(
    r"\b(refer(?:ring|s)?|consult|look\s+at|take\s+a\s+look|see\s+the|read\s+the|"
    r"check(?:\s+out)?|have\s+a\s+look)\b", re.I)
_SUBJECT_RE = re.compile(r"\b(file|codebase|code|repo|repository|folder|directory|doc|document|readme)\b", re.I)

_URL_RE = re.compile(r"https?://[^\s\"'<>)]+", re.I)
# ~/..., /abs/path, or a project-relative path that has a slash and a file
# extension (so a bare word like "attendance" isn't mistaken for a path).
_PATH_RE = re.compile(r"(?:~|/)[\w.\-/]+|[\w.\-]+(?:/[\w.\-]+)+")

_MAX_FILE_CHARS = 12000
_MAX_TOTAL_CHARS = 30000
_MAX_REFS = 6
_MAX_DIR_FILES = 8
_TEXT_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".md", ".txt", ".json", ".yaml", ".yml",
             ".toml", ".cfg", ".ini", ".sh", ".sql", ".html", ".css", ".java", ".go", ".rb",
             ".rs", ".c", ".h", ".cpp", ".swift", ".kt", ".env.example"}


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", text or "") if s.strip()]


def detect(narration: str) -> list[dict]:
    """Referral targets in the narration: [{raw, kind: 'url'|'path'}]. A target
    is kept only when its sentence also carries a referral cue (and, for a bare
    path, a subject word like 'file'/'codebase'), so we don't fetch things the
    user merely mentioned in passing."""
    found: list[dict] = []
    seen: set[str] = set()
    for sent in _sentences(narration):
        has_cue = bool(_CUE_RE.search(sent))
        for m in _URL_RE.findall(sent):
            url = m.rstrip(".,);]")
            if has_cue and url not in seen:
                seen.add(url)
                found.append({"raw": url, "kind": "url"})
        if not (has_cue and _SUBJECT_RE.search(sent)):
            continue
        for m in _PATH_RE.findall(sent):
            tok = m.rstrip(".,);]")
            # a real path, not a word with a stray slash (e.g. "and/or"):
            # absolute/home, OR a nested path (>=2 slashes), OR a file with an
            # extension in its last segment.
            looks_path = (tok.startswith(("~", "/"))
                          or tok.count("/") >= 2
                          or bool(re.search(r"/[\w.\-]+\.[A-Za-z0-9]{1,6}$", tok)))
            if looks_path and tok not in seen and len(tok) > 3:
                seen.add(tok)
                found.append({"raw": tok, "kind": "path"})
    return found[:_MAX_REFS]


def _read_text_file(p: Path) -> str | None:
    try:
        if p.stat().st_size > 2 * _MAX_FILE_CHARS * 4:  # skip clearly-huge files
            return f"[{p.name}: too large to include]"
        data = p.read_text(errors="strip")
    except (UnicodeDecodeError, ValueError):
        return None  # binary
    except OSError:
        return None
    return data[:_MAX_FILE_CHARS]


def _resolve(raw: str, root: Path) -> Path | None:
    raw = raw.strip()
    try:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = (root / raw)
        return p
    except (OSError, RuntimeError, ValueError):
        return None


def _gather_url(url: str) -> dict:
    from .. import net_guard

    try:
        # A user-named address: ordinary people on the shared server can't point
        # this at the server's own network.
        raw = net_guard.fetch_text(url, timeout=15, max_bytes=_MAX_FILE_CHARS * 4,
                                   headers={"User-Agent": "aanya-learn/1.0"})
        text = re.sub(r"<[^>]+>", " ", raw)  # crude de-HTML
        text = re.sub(r"\s+", " ", text).strip()[:_MAX_FILE_CHARS]
        return {"raw": url, "kind": "url", "ok": True, "content": text}
    except Exception as exc:  # network is best-effort
        return {"raw": url, "kind": "url", "ok": False, "error": str(exc)[:200]}


def _gather_path(raw: str, root: Path) -> dict:
    p = _resolve(raw, root)
    if p is None or not p.exists():
        return {"raw": raw, "kind": "path", "ok": False, "error": "not found on this machine"}
    if p.is_file():
        body = _read_text_file(p)
        if body is None:
            return {"raw": raw, "kind": "file", "ok": False, "error": "not a readable text file"}
        return {"raw": raw, "kind": "file", "ok": True, "resolved": str(p), "content": body}
    # directory / codebase: a shallow listing plus a few small text files
    listing, files, budget = [], [], _MAX_TOTAL_CHARS
    try:
        entries = sorted(p.iterdir())[:200]
    except OSError:
        entries = []
    for e in entries:
        listing.append(e.name + ("/" if e.is_dir() else ""))
    # prefer README/docs, then other small text files
    cand = [e for e in entries if e.is_file() and (
        e.name.lower().startswith("readme") or e.suffix.lower() in _TEXT_EXT)]
    cand.sort(key=lambda e: (not e.name.lower().startswith("readme"), e.name))
    for e in cand[:_MAX_DIR_FILES]:
        body = _read_text_file(e)
        if body and budget > 0:
            snippet = body[: min(len(body), budget, 4000)]
            files.append({"name": e.name, "content": snippet})
            budget -= len(snippet)
    return {"raw": raw, "kind": "dir", "ok": True, "resolved": str(p),
            "listing": listing, "files": files}


def _allowed_local() -> bool:
    """Local file reads only where learn-mode actually belongs — the owner's own
    machine. On a shared production server a user's spoken path must not read
    server files, so local reads are skipped there (URLs still work)."""
    try:
        from .. import deployment, user_scope
        if deployment.is_production() and not user_scope.is_owner():
            return False
    except Exception:
        pass
    return True


def gather(refs: list[dict], *, root: Path | None = None) -> list[dict]:
    root = root or Path.cwd()
    out: list[dict] = []
    total = 0
    for ref in refs:
        if total > _MAX_TOTAL_CHARS:
            break
        if ref["kind"] == "url":
            res = _gather_url(ref["raw"])
        elif _allowed_local():
            res = _gather_path(ref["raw"], root)
        else:
            res = {"raw": ref["raw"], "kind": "path", "ok": False, "error": "local reads disabled here"}
        total += len(res.get("content") or "") + sum(len(f.get("content", "")) for f in res.get("files", []))
        out.append(res)
    return out


def render(gathered: list[dict]) -> str:
    """A compact block for the extraction prompt. Empty string if nothing
    useful was read."""
    parts = []
    for g in gathered:
        if not g.get("ok"):
            continue
        if g["kind"] == "dir":
            listing = ", ".join(g.get("listing", [])[:60])
            parts.append(f"### Referenced codebase/folder: {g['raw']}\nContents: {listing}")
            for f in g.get("files", []):
                parts.append(f"--- {f['name']} ---\n{f['content']}")
        else:
            parts.append(f"### Referenced {g['kind']}: {g['raw']}\n{g.get('content', '')}")
    return "\n\n".join(parts).strip()

"""wikipedia_revision — Wikipedia AS OF A DATE, the way a person does it with
"View history": the last revision on or before a date, that revision's text,
its images, its external links, and how many edits happened in a window.

Why: questions phrased "according to Wikipedia in 2020", "the latest 2022
version", "the last June 2023 version", "how many revisions before release"
are answered from the page's REVISION HISTORY, not the live page and not a
reconstruction from other sources. The GAIA validation run lost seven
questions by not doing exactly this. All via the public MediaWiki API.

Actions
  revision_at   (title, as_of)            -> revid, timestamp, permanent oldid URL
  page_at       (title, as_of, format, find, max_chars)
                                          -> that revision's text / wikitext / html
  images_at     (title, as_of)            -> images rendered in that revision (article images vs small icons)
  links_at      (title, as_of, find)      -> external links in that revision (filterable, e.g. "twitter.com")
  count_revisions (title, start, end)     -> number of edits in [start, end]

Dates: "2022-12-31" (whole day, UTC) or an ISO datetime. `as_of` means "at
the end of that date". Any language wiki via `lang` (default "en").
"""

from __future__ import annotations

import html as _html
import json
import re
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser

from .base import Tool
from .registry import register

_UA = "aanya-orchestrator/1.0 (personal assistant; contact: local)"
_TIMEOUT = 30
_ACTIONS = ("revision_at", "page_at", "images_at", "links_at", "count_revisions")


# ---------------------------------------------------------------- helpers

def _api(lang: str, params: dict) -> dict:
    params = dict(params, format="json", formatversion="2")
    url = f"https://{lang}.wikipedia.org/w/api.php?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
        data = json.loads(r.read().decode("utf-8"))
    if "error" in data:
        raise RuntimeError(data["error"].get("info") or str(data["error"]))
    return data


def _ts(value: str, end_of_day: bool) -> str:
    """ISO date/datetime -> MediaWiki timestamp (UTC)."""
    v = (value or "").strip()
    if not v:
        raise ValueError("a date is required")
    if re.fullmatch(r"\d{4}", v):
        v = f"{v}-12-31" if end_of_day else f"{v}-01-01"
    elif re.fullmatch(r"\d{4}-\d{2}", v):
        # month: end -> last day (walk from the 28th), start -> 1st
        if end_of_day:
            y, m = map(int, v.split("-"))
            d = 28
            while True:
                try:
                    datetime(y, m, d + 1)
                    d += 1
                except ValueError:
                    break
            v = f"{v}-{d:02d}"
        else:
            v = f"{v}-01"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        v += "T23:59:59" if end_of_day else "T00:00:00"
    dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _revision_at(lang: str, title: str, as_of: str) -> dict:
    data = _api(lang, {
        "action": "query", "prop": "revisions", "titles": title, "redirects": 1,
        "rvlimit": 1, "rvdir": "older", "rvstart": _ts(as_of, True),
        "rvprop": "ids|timestamp|user|comment|size",
    })
    pages = data.get("query", {}).get("pages") or []
    if not pages or pages[0].get("missing"):
        raise RuntimeError(f"no such page: {title!r} on {lang}.wikipedia")
    page = pages[0]
    revs = page.get("revisions") or []
    if not revs:
        raise RuntimeError(f"{page.get('title')!r} has no revision on or before {as_of}")
    rev = revs[0]
    rev["title"] = page["title"]
    rev["url"] = f"https://{lang}.wikipedia.org/w/index.php?title={urllib.parse.quote(page['title'].replace(' ', '_'))}&oldid={rev['revid']}"
    return rev


class _Text(HTMLParser):
    """HTML -> readable text; drops scripts/styles/edit links, keeps headings."""

    _SKIP = {"script", "style", "sup"}  # sup = [1] citation markers

    def __init__(self):
        super().__init__()
        self.out: list[str] = []
        self._skip = 0
        self._skip_cls = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag in self._SKIP or "mw-editsection" in cls or "navbox" in cls or "reflist" in cls:
            self._skip += 1
        if tag in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "br", "table"):
            self.out.append("\n")
        if tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag in self._SKIP or self._skip:
            # can't know which closed the skipped class div reliably; decrement on any block close
            if tag in self._SKIP or tag == "div" or tag == "table":
                self._skip = max(0, self._skip - 1)

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)

    def text(self) -> str:
        t = "".join(self.out)
        t = _html.unescape(t)
        t = re.sub(r"[ \t]+", " ", t)
        t = re.sub(r"\n\s*\n+", "\n", t)
        return t.strip()


def _parse(lang: str, revid: int, prop: str) -> dict:
    data = _api(lang, {"action": "parse", "oldid": revid, "prop": prop, "disableeditsection": 1})
    return data["parse"]


def _windows(text: str, needle: str, width: int = 700, limit: int = 20) -> str:
    hits = [m.start() for m in re.finditer(re.escape(needle), text, re.I)]
    if not hits:
        return f"(no occurrence of {needle!r} in this revision's text)"
    parts = []
    last_end = -1
    for h in hits:
        a, b = max(0, h - width), min(len(text), h + len(needle) + width)
        if a < last_end:
            continue
        parts.append(f"... {text[a:b]} ...")
        last_end = b
        if len(parts) >= limit:
            break
    return f"{len(hits)} occurrence(s) of {needle!r}; showing {len(parts)} window(s):\n\n" + "\n\n".join(parts)


def _int_attr(a: dict, key: str) -> int | None:
    v = a.get(key)
    if v is None:
        return None
    m = re.match(r"\d+", str(v))
    return int(m.group()) if m else None


class _Imgs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.imgs: list[dict] = []
        self._in_navbox = 0
        self._in_infobox = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag in ("div", "table") and "navbox" in cls:
            self._in_navbox += 1
        if tag == "table" and "infobox" in cls:
            self._in_infobox += 1
        if tag == "img":
            src = a.get("src") or ""
            w, h = _int_attr(a, "width"), _int_attr(a, "height")
            self.imgs.append({
                "src": src.split("/")[-1] if src else "", "width": w, "height": h,
                "alt": (a.get("alt") or "")[:80], "navbox": bool(self._in_navbox),
                "infobox": bool(self._in_infobox),
            })

    def handle_endtag(self, tag):
        if tag in ("div", "table") and self._in_navbox:
            self._in_navbox -= 1
        if tag == "table" and self._in_infobox:
            self._in_infobox -= 1


# ---------------------------------------------------------------- actions

def _act_revision_at(lang, title, as_of, **_):
    rev = _revision_at(lang, title, as_of)
    return json.dumps({"title": rev["title"], "revid": rev["revid"], "timestamp": rev["timestamp"],
                       "user": rev.get("user"), "size_bytes": rev.get("size"), "url": rev["url"]}, indent=1)


def _act_page_at(lang, title, as_of, format="text", find=None, max_chars=40000, **_):
    rev = _revision_at(lang, title, as_of)
    head = f"{rev['title']} — revision {rev['revid']} of {rev['timestamp']} ({rev['url']})\n"
    fmt = (format or "text").lower()
    if fmt == "wikitext":
        body = _parse(lang, rev["revid"], "wikitext")["wikitext"]
    else:
        raw = _parse(lang, rev["revid"], "text")["text"]
        if fmt == "html":
            body = raw
        else:
            p = _Text()
            p.feed(raw)
            body = p.text()
    if find:
        return head + _windows(body, find)
    max_chars = int(max_chars or 40000)
    if len(body) > max_chars:
        body = body[:max_chars] + f"\n... [truncated at {max_chars} of {len(body)} chars — use `find` to target a passage]"
    return head + body


def _act_images_at(lang, title, as_of, **_):
    rev = _revision_at(lang, title, as_of)
    raw = _parse(lang, rev["revid"], "text")["text"]
    p = _Imgs()
    p.feed(raw)
    article, icons, navbox = [], [], []
    for im in p.imgs:
        w, h = im["width"] or 0, im["height"] or 0
        if im["navbox"]:
            navbox.append(im)
        elif (w and w < 40) or (h and h < 40):
            icons.append(im)
        else:
            article.append(im)
    lines = [f"{rev['title']} — revision {rev['revid']} of {rev['timestamp']} ({rev['url']})",
             f"images rendered in the article body (width/height >= 40px, outside navboxes): {len(article)}",
             f"small icons (< 40px, e.g. flags, wikidata/edit pencils): {len(icons)}",
             f"images inside navboxes at the bottom: {len(navbox)}",
             f"raw <img> tags total: {len(p.imgs)}", ""]
    for im in article:
        lines.append(f"- {im['src']}  {im['width']}x{im['height']}  {'[infobox] ' if im['infobox'] else ''}{im['alt']}")
    if icons:
        lines.append("\nicons: " + ", ".join(f"{i['src']} ({i['width']}x{i['height']})" for i in icons[:40]))
    lines.append("\nNote: 'visually count the images on the page' usually means the article-body count above; "
                 "decide whether the question intends to include the infobox image and icons.")
    return "\n".join(lines)


def _act_links_at(lang, title, as_of, find=None, **_):
    rev = _revision_at(lang, title, as_of)
    links = _parse(lang, rev["revid"], "externallinks").get("externallinks") or []
    if find:
        sel = [l for l in links if find.lower() in l.lower()]
        return (f"{rev['title']} — revision {rev['revid']} of {rev['timestamp']}: "
                f"{len(sel)} of {len(links)} external links contain {find!r}\n" + "\n".join(sel[:200]))
    return (f"{rev['title']} — revision {rev['revid']} of {rev['timestamp']}: {len(links)} external links\n"
            + "\n".join(links[:300]) + ("\n... (truncated)" if len(links) > 300 else ""))


def _act_count_revisions(lang, title, start=None, end=None, **_):
    if not start and not end:
        raise ValueError("count_revisions needs start and/or end")
    params = {"action": "query", "prop": "revisions", "titles": title, "redirects": 1,
              "rvlimit": "max", "rvdir": "older", "rvprop": "ids|timestamp"}
    if end:
        params["rvstart"] = _ts(end, True)      # newest bound
    if start:
        params["rvend"] = _ts(start, False)     # oldest bound
    total, first, last, cont, page_title = 0, None, None, None, title
    for _ in range(200):  # 200 * 500 revs — more than any article
        if cont:
            params["rvcontinue"] = cont
        data = _api(lang, params)
        pages = data.get("query", {}).get("pages") or []
        if not pages or pages[0].get("missing"):
            raise RuntimeError(f"no such page: {title!r}")
        page_title = pages[0]["title"]
        revs = pages[0].get("revisions") or []
        for r in revs:
            total += 1
            if first is None:
                first = r
            last = r
        cont = data.get("continue", {}).get("rvcontinue")
        if not cont:
            break
    return json.dumps({"title": page_title, "revisions": total,
                       "window": {"start": start, "end": end},
                       "newest": first and {"revid": first["revid"], "timestamp": first["timestamp"]},
                       "oldest": last and {"revid": last["revid"], "timestamp": last["timestamp"]}}, indent=1)


def _wikipedia_revision(action: str, title: str, as_of: str | None = None, lang: str = "en",
                        start: str | None = None, end: str | None = None, format: str = "text",
                        find: str | None = None, max_chars: int = 40000) -> str:
    action = (action or "").strip().lower()
    if action not in _ACTIONS:
        return f"error: unknown action {action!r}; one of {', '.join(_ACTIONS)}"
    if not (title or "").strip():
        return "error: title is required"
    lang = (lang or "en").strip().lower() or "en"
    if action != "count_revisions" and not as_of:
        return f"error: {action} needs as_of (a date such as 2022-12-31; 'end of that day' is assumed)"
    fn = {"revision_at": _act_revision_at, "page_at": _act_page_at, "images_at": _act_images_at,
          "links_at": _act_links_at, "count_revisions": _act_count_revisions}[action]
    try:
        return fn(lang=lang, title=title.strip(), as_of=as_of, start=start, end=end,
                  format=format, find=find, max_chars=max_chars)
    except Exception as e:
        return f"error: {type(e).__name__}: {str(e)[:300]}"


register(Tool(
    name="wikipedia_revision",
    description=(
        "Wikipedia AS OF A DATE, via its revision history — what a person gets from 'View history'. "
        "Use it whenever a question says 'according to Wikipedia in <year>', 'the latest <year> "
        "version', 'the last <month> version', 'as of <date>', or asks how many revisions/edits a "
        "page had before a date. Actions: revision_at (revid + permanent oldid URL), page_at (that "
        "revision's text; format=text|wikitext|html; use `find` to get windows around a phrase "
        "instead of the whole article), images_at (images rendered in that revision, article "
        "images vs small icons), links_at (external links in that revision, filter with `find`, "
        "e.g. 'twitter.com'), count_revisions (edits between start and end). Dates are ISO "
        "(2022, 2022-12, 2022-12-31 or a datetime); as_of means end of that date, UTC. Never "
        "reconstruct an as-of-date value from other sources when the revision itself is available."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(_ACTIONS)},
            "title": {"type": "string", "description": "Article title (redirects are followed), e.g. 'Lego' or 'August 1'."},
            "as_of": {"type": "string", "description": "Date the revision must be on or before: 2022, 2022-12, 2022-12-31, or ISO datetime."},
            "lang": {"type": "string", "description": "Language subdomain, default 'en'."},
            "start": {"type": "string", "description": "count_revisions: window start date (inclusive)."},
            "end": {"type": "string", "description": "count_revisions: window end date (inclusive)."},
            "format": {"type": "string", "enum": ["text", "wikitext", "html"], "description": "page_at: output format (default text)."},
            "find": {"type": "string", "description": "page_at: return ~700-char windows around this phrase instead of the whole page; links_at: substring filter."},
            "max_chars": {"type": "integer", "description": "page_at: truncate the page text at this many characters (default 40000)."},
        },
        "required": ["action", "title"],
    },
    handler=_wikipedia_revision,
    parallel_safe=True,
))

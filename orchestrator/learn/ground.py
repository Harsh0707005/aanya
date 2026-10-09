"""Check learned knowledge against the addresses the browser actually visited.

The extraction model hears the narration, and people misspeak: "it's
deepseek dot AI... just a second... it's platform.deepseek.com". The recorder
logged every URL the browser really loaded, so an address the model wrote
down is checked against that list:

  * a host that was visited is kept;
  * a host that was not visited but is plainly the same site (same brand, or
    one brand inside the other: 'aanya.local' vs 'doitaanya.com') is
    rewritten to the visited one, keeping its path;
  * anything else is dropped: a landmark or fact that names it is removed,
    a procedure that navigates to it is removed.

Then duplicates created by the rewrite are folded: landmarks with the same
text, facts with the same text, and procedures on the same host that open
the same page are merged into one.

When the recording visited no web page at all (teaching a desktop app), the
knowledge is returned unchanged.
"""
from __future__ import annotations

import re
import urllib.parse

_URL_RE = re.compile(r"https?://[^\s,;)\"'<>]+", re.I)
_BARE_RE = re.compile(r"(?<![\w@/.-])((?:[a-z0-9-]+\.)+[a-z]{2,})((?:/[^\s,;)\"'<>]*)?)", re.I)
_SECOND_LEVEL = {"ac", "co", "com", "edu", "gov", "net", "org"}


def _host(url: str) -> str:
    try:
        u = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
    except ValueError:
        return ""
    h = (u.hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def _brand(host: str) -> str:
    parts = [p for p in host.split(".") if p]
    if len(parts) < 2:
        return host
    if len(parts) >= 3 and parts[-2] in _SECOND_LEVEL and len(parts[-1]) == 2:
        return parts[-3]
    return parts[-2]


def observed_hosts(events: list[dict]) -> list[str]:
    seen: list[str] = []
    for e in events or []:
        url = str(e.get("url") or "")
        if e.get("type") == "url" and url.lower().startswith(("http://", "https://")):
            h = _host(url)
            if h and h not in seen:
                seen.append(h)
    return seen


_KNOWN_BROWSERS = {
    "com.apple.safari": "Safari",
    "com.google.chrome": "Google Chrome",
    "company.thebrowser.browser": "Arc",
    "org.mozilla.firefox": "Firefox",
    "com.microsoft.edgemac": "Microsoft Edge",
    "com.brave.browser": "Brave Browser",
    "com.operasoftware.operagx": "Opera GX",
    "com.operasoftware.opera": "Opera",
}


def observed_browsers(events: list[dict]) -> dict[str, str]:
    """{host: browser app name} — the browser each site was shown in. The
    user's logins live in THAT browser, so a later visit should use it rather
    than the automation browser, which is signed into nothing of theirs."""
    names: dict[str, str] = {}
    for e in events or []:
        bid = str(e.get("bundle_id") or "").lower()
        if e.get("type") == "app" and bid and e.get("name"):
            names[bid] = str(e["name"])
    out: dict[str, str] = {}
    for e in events or []:
        url = str(e.get("url") or "")
        bid = str(e.get("bundle_id") or "").lower()
        if e.get("type") != "url" or not bid or not url.lower().startswith(("http://", "https://")):
            continue
        name = names.get(bid) or _KNOWN_BROWSERS.get(bid)
        h = _host(url)
        if h and name and h not in out:
            out[h] = name
    return out


class _Mapper:
    def __init__(self, observed: list[str]):
        self.observed = observed

    def host(self, h: str) -> str | None:
        h = (h or "").lower().removeprefix("www.")
        if not h:
            return None
        if h in self.observed:
            return h
        for o in self.observed:  # sub/parent domain of a visited host
            if o.endswith("." + h) or h.endswith("." + o):
                return o
        b = _brand(h)
        matches = []
        for o in self.observed:
            ob = _brand(o)
            if b == ob or (min(len(b), len(ob)) >= 4 and (b in ob or ob in b)):
                matches.append(o)
        return matches[0] if len(matches) == 1 else None

    def url(self, url: str) -> str | None:
        h = self.host(_host(url))
        if h is None:
            return None
        u = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
        return urllib.parse.urlunsplit(("https", h, u.path, u.query, u.fragment))

    def text(self, text: str) -> tuple[str, bool]:
        """(rewritten text, ok). ok is False when it names a web address that
        was not visited and cannot be mapped to one that was."""
        bad = False

        def sub_url(m):
            nonlocal bad
            fixed = self.url(m.group(0))
            if fixed is None:
                bad = True
                return m.group(0)
            return fixed

        def sub_bare(m):
            nonlocal bad
            host = m.group(1)
            if "." not in host or re.fullmatch(r"[\w-]+\.(py|js|ts|md|json|txt|sh|jpg|png|pdf)", host, re.I):
                return m.group(0)
            mapped = self.host(host)
            if mapped is None:
                # Only a web address whose brand looks like a visited site is
                # judged; other dotted words (file names, versions) are left.
                if any(_brand(host.lower()) == _brand(o) for o in self.observed):
                    bad = True
                return m.group(0)
            return mapped + (m.group(2) or "")

        out = _URL_RE.sub(sub_url, text)
        # Bare hosts outside URLs (the URL pass already rewrote those).
        parts = re.split(r"(https?://[^\s,;)\"'<>]+)", out)
        out = "".join(p if i % 2 else _BARE_RE.sub(sub_bare, p) for i, p in enumerate(parts))
        return _collapse_alternatives(out), not bad


def _norm_url(u: str) -> str:
    return u.lower().rstrip(".!?:").removeprefix("https://").removeprefix("http://").removeprefix("www.").rstrip("/")


def _collapse_alternatives(text: str) -> str:
    """'X or X' left behind after both alternatives map to the same address."""
    pat = re.compile(r"((?:https?://)?[\w.-]+\.[a-z]{2,}(?:/[^\s,;()]*)?)(\s*(\()?\s*(?:,|or|/|and)\s*)"
                     r"((?:https?://)?[\w.-]+\.[a-z]{2,}(?:/[^\s,;()]*)?)(\))?", re.I)

    def one(m):
        if _norm_url(m.group(1)) != _norm_url(m.group(4)):
            return m.group(0)
        tail = m.group(4)[len(m.group(4).rstrip(".!?:")):]
        # Keep an unmatched ')' that belonged to the surrounding text.
        close = m.group(5) if (m.group(5) and not m.group(3)) else ""
        return m.group(1).rstrip(".!?:") + tail + close

    prev = None
    while prev != text:
        prev = text
        text = pat.sub(one, text)
    return text


def _navigated(proc: dict) -> set[str]:
    return {_norm_url(str(s["arguments"].get("url") or "")) for s in proc.get("steps") or []
            if s.get("tool") == "browser_navigate" and s.get("arguments", {}).get("url")}


def _merge_procs(a: dict, b: dict) -> dict:
    base, other = (a, b) if len(a.get("steps_text") or []) >= len(b.get("steps_text") or []) else (b, a)
    merged = dict(base)
    names = {p["name"] for p in base.get("params") or []}
    merged["params"] = list(base.get("params") or []) + [p for p in other.get("params") or [] if p["name"] not in names]
    if len(other.get("description") or "") > len(base.get("description") or ""):
        merged["description"] = other["description"]
    if len(other.get("steps") or []) > len(base.get("steps") or []) and not base.get("steps"):
        merged["steps"] = other["steps"]
    return merged


def ground(knowledge: dict, events: list[dict]) -> dict:
    observed = observed_hosts(events)
    if not observed:
        return knowledge
    m = _Mapper(observed)
    out = dict(knowledge)

    sites: dict[str, list[dict]] = {}
    for site in knowledge.get("sites") or []:
        host = m.host(site.get("host", ""))
        if host is None:
            continue
        bucket = sites.setdefault(host, [])
        for lm in site.get("landmarks") or []:
            note, ok = m.text(lm["note"])
            if ok and note.lower() not in {x["note"].lower() for x in bucket}:
                bucket.append({"kind": lm["kind"], "note": note})
    out["sites"] = [{"host": h, "landmarks": lms} for h, lms in sites.items() if lms]

    procs: list[dict] = []
    for p in knowledge.get("procedures") or []:
        p = dict(p)
        steps, ok = [], True
        for st in p.get("steps") or []:
            args = dict(st.get("arguments") or {})
            if st.get("tool") == "browser_navigate" and args.get("url") and "{{" not in str(args["url"]):
                fixed = m.url(str(args["url"]))
                if fixed is None:
                    ok = False
                    break
                args["url"] = fixed
            steps.append({"tool": st["tool"], "arguments": args})
        if not ok:
            continue
        p["steps"] = steps
        texts = [m.text(t) for t in p.get("steps_text") or []]
        if any(not good for _, good in texts):
            continue
        p["steps_text"] = [t for t, _ in texts]
        p["description"] = m.text(p.get("description") or "")[0]
        where = (p.get("where") or "").split()
        if where and "." in where[0]:
            mapped_where = m.host(_host(where[0]))
            if mapped_where:
                p["where"] = mapped_where
        # Fold into an earlier procedure that opens the same page.
        for i, q in enumerate(procs):
            if _navigated(p) and _navigated(p) & _navigated(q):
                procs[i] = _merge_procs(q, p)
                break
        else:
            procs.append(p)
    out["procedures"] = procs

    facts = []
    for f in knowledge.get("facts") or []:
        text, ok = m.text(f)
        if ok and text.lower() not in {x.lower() for x in facts}:
            facts.append(text)
    out["facts"] = facts
    out["summary"] = m.text(knowledge.get("summary") or "")[0]

    browsers = observed_browsers(events)
    if browsers:
        for site in out["sites"]:
            if site["host"] in browsers:
                site["browser"] = browsers[site["host"]]
        for p in out["procedures"]:
            hosts = [_host(str(s["arguments"].get("url") or "")) for s in p.get("steps") or []
                     if s.get("tool") == "browser_navigate"]
            hosts += [p.get("where") or ""]
            for h in hosts:
                h = m.host(h) if h else None
                if h and h in browsers:
                    p["browser"] = browsers[h]
                    break
    return out

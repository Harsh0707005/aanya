"""Deterministic, offline person-name / role / context extraction from TEXT.

Never looks at image pixels. Used always at ingest; the optional LLM summary
pass (``summary.py``) merges/refines these fields when enabled.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional
from urllib.parse import unquote, urlparse

# Leading honorifics / titles split off into person_roles when easy.
_HONORIFICS: tuple[str, ...] = (
    "Dr",
    "Dr.",
    "Prof",
    "Prof.",
    "Professor",
    "Sir",
    "Madam",
    "Madame",
    "Lord",
    "Lady",
    "Shri",
    "Smt",
    "Smt.",
    "Sri",
    "Swami",
    "Pandit",
    "Pt",
    "Pt.",
    "Mr",
    "Mr.",
    "Mrs",
    "Mrs.",
    "Ms",
    "Ms.",
    "Miss",
    "Hon",
    "Hon.",
    "Honourable",
    "Honorable",
    "Rt",
    "Rt.",
    "Rev",
    "Rev.",
    "Father",
    "Sister",
    "Saint",
    "St",
    "St.",
)

# Role phrases commonly preceding a name ("Prime Minister Narendra Modi").
_ROLE_PREFIXES: tuple[str, ...] = (
    "Prime Minister",
    "President",
    "Vice President",
    "Vice-President",
    "Chief Minister",
    "Governor",
    "Mayor",
    "Minister",
    "Secretary",
    "Director",
    "CEO",
    "CTO",
    "CFO",
    "COO",
    "Chairman",
    "Chairwoman",
    "Chairperson",
    "Founder",
    "Co-founder",
    "Coach",
    "Captain",
    "Actor",
    "Actress",
    "Singer",
    "Musician",
    "Composer",
    "Director",
    "Producer",
    "Writer",
    "Author",
    "Poet",
    "Scientist",
    "Astronaut",
    "Cricketer",
    "Footballer",
    "Boxer",
    "Athlete",
    "Player",
    "Judge",
    "Justice",
    "General",
    "Colonel",
    "Admiral",
    "Ambassador",
    "King",
    "Queen",
    "Prince",
    "Princess",
    "Mahatma",
    "Maharaja",
    "Maharani",
)

# Sentence-initial / common words that look capitalized but aren't names.
_STOP: frozenset[str] = frozenset(
    {
        "the",
        "a",
        "an",
        "and",
        "or",
        "of",
        "in",
        "on",
        "at",
        "to",
        "for",
        "from",
        "by",
        "with",
        "as",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "his",
        "her",
        "their",
        "our",
        "your",
        "my",
        "he",
        "she",
        "they",
        "we",
        "you",
        "i",
        "who",
        "whom",
        "which",
        "what",
        "when",
        "where",
        "why",
        "how",
        "new",
        "old",
        "first",
        "last",
        "next",
        "previous",
        "image",
        "photo",
        "photograph",
        "picture",
        "portrait",
        "file",
        "page",
        "article",
        "wikipedia",
        "commons",
        "wikimedia",
        "gallery",
        "home",
        "about",
        "contact",
        "click",
        "here",
        "read",
        "more",
        "view",
        "download",
        "share",
        "foundation",
        "creative",
        "organization",
        "organisation",
        "website",
        "homepage",
        "inc",
        "ltd",
        "llc",
        "corp",
        "corporation",
        "company",
        "ministry",
        "department",
        "university",
        "college",
        "museum",
        "library",
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "india",
        "indian",
        "american",
        "british",
        "english",
        "french",
        "german",
        "chinese",
        "japanese",
        "world",
        "national",
        "international",
        "official",
        "press",
        "release",
        "news",
        "times",
        "today",
        "year",
        "years",
        "day",
        "days",
        "left",
        "right",
        "top",
        "bottom",
        "center",
        "centre",
        "unknown",
        "untitled",
        "default",
        "null",
        "none",
    }
)

# Multi-token org / site names that look capitalized like people but aren't.
_ORG_PHRASES: frozenset[str] = frozenset(
    {
        "wikimedia foundation",
        "creative commons",
        "wikipedia foundation",
        "wikimedia commons",
        "wikimedia project",
        "free software foundation",
        "open street map",
        "openstreetmap",
        "united nations",
        "world health organization",
        "world health organisation",
        "european union",
        "white house",
        "supreme court",
        "high court",
        "house of commons",
        "house of lords",
        "house of representatives",
        "lok sabha",
        "rajya sabha",
        # News / museum / app-store chrome harvested from crawled pages.
        "the guardian",
        "guardian holidays",
        "travel deals",
        "city breaks",
        "app store",
        "google play",
        "play store",
        "world news app",
        "world news",
        "news app",
        "official bbc",
        "doctor who merch",
        "solar system exploration",
        "rijksmuseum amsterdam",
        "smithsonian american art museum national portrait gallery",
        "national portrait gallery",
        "watch live",
        "sign in",
        "log in",
    }
)

# Single tokens that mark nav/footer/ads chrome. A candidate containing any of
# these is rejected unless it is otherwise strongly name-like (curated Indian
# first+surname, or initialed form like "A. P. J. Abdul Kalam").
_CHROME_TOKENS: frozenset[str] = frozenset(
    {
        "guardian",
        "bbc",
        "holidays",
        "merch",
        "store",
        "shop",
        "tickets",
        "subscription",
        "newsletter",
        "expedition",
        "rijksmuseum",
        "smithsonian",
        "podcast",
        "weather",
        "sport",
        "culture",
        "lifestyle",
        "video",
        "official",
        "play",
        "google",
        "app",
        "deals",
        "breaks",
        "travel",
        "news",
        "watch",
        "live",
        "sign",
        "login",
        "log",
        "solar",
        "system",
        "exploration",
        "portrait",  # "National Portrait Gallery" chrome; real "Portrait of X" handled elsewhere
        "gallery",
        "museum",
        "amsterdam",
    }
)

# Institution / place vocabulary — reject when the candidate is made of these
# (plus stopwords), e.g. "National Portrait Gallery", "Harvard University".
_INSTITUTION_TOKENS: frozenset[str] = frozenset(
    {
        "museum",
        "gallery",
        "university",
        "college",
        "institute",
        "ministry",
        "department",
        "corporation",
        "limited",
        "pvt",
        "inc",
        "ltd",
        "llc",
        "corp",
        "company",
        "foundation",
        "library",
        "academy",
        "school",
        "hospital",
        "centre",
        "center",
    }
)

# Article / stopword first tokens for the "The Guardian" structural rule.
_LEADING_ARTICLE_TOKENS: frozenset[str] = frozenset({"the", "a", "an"})

_ORG_CONTEXT_RE = re.compile(
    r"(?:"
    r"https?://|www\.|"
    r"\b(?:foundation|commons|wikipedia|wikimedia|creativecommons)\b|"
    r"\b(?:official\s+website|home\s*page)\b"
    r")",
    re.IGNORECASE,
)

_HONORIFIC_RE = re.compile(
    r"^(?:" + "|".join(re.escape(h) for h in sorted(_HONORIFICS, key=len, reverse=True)) + r")\s+",
    re.IGNORECASE,
)
_ROLE_PREFIX_RE = re.compile(
    r"^(?:"
    + "|".join(re.escape(r) for r in sorted(_ROLE_PREFIXES, key=len, reverse=True))
    + r")\s+",
    re.IGNORECASE,
)

# Multi-token Capitalized sequences, allowing initials (A. P. J. Abdul Kalam).
_NAME_CANDIDATE_RE = re.compile(
    r"\b("
    r"(?:[A-Z][a-z]+|[A-Z]\.)(?:\s+(?:[A-Z][a-z]+|[A-Z]\.|[A-Z]{1,3}))+"
    r"|"
    r"[A-Z][a-z]+(?:-[A-Z][a-z]+)+"
    r")\b"
)

# Filename patterns: Mary_Kom_2012.jpg, narendra-modi-portrait.png
_FILENAME_NAME_RE = re.compile(
    r"^([A-Za-z][A-Za-z0-9]+(?:[_-][A-Za-z][A-Za-z0-9]+){1,4})"
)

_TRAILING_PUNCT_RE = re.compile(r"[\s,.;:!?\"'”)\]}]+$")
_LEADING_PUNCT_RE = re.compile(r"^[\s,.;:!?\"'({\[]+")
_WS_RE = re.compile(r"\s+")
_URLISH_RE = re.compile(r"(?:https?://|www\.|\.com\b|\.org\b|\.in\b)", re.IGNORECASE)

# Discovery sources that already identify a specific person (Commons SDC /
# Wikidata image claims). Seeds from these are trusted once they also pass
# personal-name validation — categories/file titles still get rejected.
_PERSON_PRECISE_SOURCES: frozenset[str] = frozenset(
    {
        "commons_depicts",
        "wikidata_p18",
        "wikidata",
    }
)


@dataclass
class NameExtraction:
    person_names: list[str] = field(default_factory=list)
    person_roles: list[str] = field(default_factory=list)
    context: str = ""
    names_source: str = "heuristic"  # heuristic | llm | merged
    description: str = ""  # LLM short description when present
    summary_json: dict[str, Any] = field(default_factory=dict)

    def as_store_kwargs(self) -> dict[str, Any]:
        return {
            "person_names": self.person_names or None,
            "person_roles": self.person_roles or None,
            "context": self.context or None,
            "names_source": self.names_source or None,
            "summary": self.description or None,
            "summary_json": self.summary_json or None,
        }


def normalize_display_name(raw: str) -> str:
    """Trim, collapse whitespace, strip trailing punctuation. Keep display casing."""
    if not raw:
        return ""
    s = _WS_RE.sub(" ", str(raw)).strip()
    s = _LEADING_PUNCT_RE.sub("", s)
    s = _TRAILING_PUNCT_RE.sub("", s)
    return s.strip()


def _case_key(name: str) -> str:
    return _WS_RE.sub(" ", (name or "").strip()).casefold()


def _is_stop_token(tok: str) -> bool:
    t = tok.strip(".").casefold()
    return not t or t in _STOP or t.isdigit()


def _curated_indian_tokens() -> frozenset[str]:
    """First names + surnames from namegen (lazy — namegen imports this module)."""
    cached = getattr(_curated_indian_tokens, "_cache", None)
    if cached is not None:
        return cached
    from .namegen import _FEMALE_FIRST, _MALE_FIRST, _SURNAMES_BY_REGION

    toks: set[str] = set()
    for n in _MALE_FIRST:
        toks.add(n.casefold())
    for n in _FEMALE_FIRST:
        toks.add(n.casefold())
    for surnames in _SURNAMES_BY_REGION.values():
        for s in surnames:
            toks.add(s.casefold())
    result = frozenset(toks)
    _curated_indian_tokens._cache = result  # type: ignore[attr-defined]
    return result


def _is_curated_indian_token(tok: str) -> bool:
    t = tok.strip(".").casefold()
    return bool(t) and t in _curated_indian_tokens()


def _has_initial_tokens(parts: list[str]) -> bool:
    return any(len(p) <= 2 and p.endswith(".") for p in parts)


def _strongly_name_like(candidate: str, parts: list[str] | None = None) -> bool:
    """True for initialed forms or curated Indian first+surname pairs."""
    parts = parts if parts is not None else candidate.split()
    if _has_initial_tokens(parts):
        meaningful = [p for p in parts if not (len(p) <= 2 and p.endswith("."))]
        if meaningful:
            return True
    firsts = [p for p in parts if _is_curated_indian_token(p)]
    # Need at least two curated tokens (typically given + surname), or one
    # curated given name plus another non-chrome token that isn't a stop.
    if len(firsts) >= 2:
        return True
    return False


def _is_institution_phrase(candidate: str, meaningful: list[str]) -> bool:
    """True when the phrase is entirely institution/place vocabulary (+ stops)."""
    if not meaningful:
        return False
    if not any(p.casefold() in _INSTITUTION_TOKENS for p in meaningful):
        return False
    return all(
        p.casefold() in _INSTITUTION_TOKENS or _is_stop_token(p) for p in meaningful
    )


def _has_chrome_token(meaningful: list[str]) -> bool:
    return any(p.casefold() in _CHROME_TOKENS for p in meaningful)


def _looks_like_name(candidate: str) -> bool:
    parts = candidate.split()
    if len(parts) < 2:
        return False
    meaningful = [p for p in parts if not (len(p) <= 2 and p.endswith("."))]
    if len(meaningful) < 1:
        return False
    stop_hits = sum(1 for p in meaningful if _is_stop_token(p))
    if stop_hits >= len(meaningful):
        return False
    # Reject if every token is a stop / role word.
    role_lower = {r.casefold() for r in _ROLE_PREFIXES}
    if all(p.casefold() in role_lower or _is_stop_token(p) for p in meaningful):
        return False
    # Organisation / website phrases (Wikimedia Foundation, Creative Commons, …).
    if _case_key(candidate) in _ORG_PHRASES:
        return False
    # "The Guardian" / "The Wire": article + one other token, unless that token
    # is a curated Indian given name or surname (keeps rare genuine forms).
    if (
        len(parts) == 2
        and parts[0].casefold() in _LEADING_ARTICLE_TOKENS
        and not _is_curated_indian_token(parts[1])
    ):
        return False
    # Entirely a place/institution phrase.
    if _is_institution_phrase(candidate, meaningful):
        return False
    # Nav/footer/ads chrome tokens — unless strongly name-like.
    if _has_chrome_token(meaningful) and not _strongly_name_like(candidate, parts):
        return False
    # Majority stop/org tokens → not a person ("Wikimedia Foundation").
    org_tokens = {
        "foundation",
        "commons",
        "wikipedia",
        "wikimedia",
        "creative",
        "organization",
        "organisation",
        "website",
        "inc",
        "ltd",
        "llc",
        "corp",
        "corporation",
        "company",
        "ministry",
        "department",
        "university",
        "college",
        "museum",
        "library",
        "gallery",
        "institute",
        "limited",
        "pvt",
    }
    org_hits = sum(1 for p in meaningful if p.casefold() in org_tokens or _is_stop_token(p))
    if org_hits >= 2 and org_hits >= len(meaningful) - 0:
        # e.g. Wikimedia + Foundation (both org/stop)
        if any(p.casefold() in org_tokens for p in meaningful):
            return False
    return True


def _reject_org_context(name: str, surrounding: str) -> bool:
    """True when ``name`` appears inside a URL/org phrase in surrounding text."""
    if not name or not surrounding:
        return False
    lower = surrounding.casefold()
    nkey = _case_key(name)
    if nkey in _ORG_PHRASES:
        return True
    # Name embedded next to org/site vocabulary or inside a URL.
    idx = lower.find(nkey)
    if idx < 0:
        return False
    window = surrounding[max(0, idx - 40) : idx + len(name) + 40]
    return bool(_ORG_CONTEXT_RE.search(window))


def split_honorific_and_role(phrase: str) -> tuple[str, list[str]]:
    """Pull leading honorifics/roles off a phrase; return (name, roles)."""
    roles: list[str] = []
    s = normalize_display_name(phrase)
    if not s:
        return "", []
    # Role prefixes first (multi-word), then honorifics.
    while True:
        m = _ROLE_PREFIX_RE.match(s)
        if not m:
            break
        roles.append(normalize_display_name(m.group(0)))
        s = s[m.end() :].lstrip()
    while True:
        m = _HONORIFIC_RE.match(s)
        if not m:
            break
        roles.append(normalize_display_name(m.group(0).rstrip(".")))
        s = s[m.end() :].lstrip()
    return normalize_display_name(s), roles


def _dedupe_keep_first(items: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        n = normalize_display_name(raw)
        if not n:
            continue
        key = _case_key(n)
        if key in seen:
            continue
        seen.add(key)
        out.append(n)
    return out


def _filename_stem_names(filename: str) -> list[str]:
    if not filename:
        return []
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    stem = unquote(stem)
    m = _FILENAME_NAME_RE.match(stem)
    if not m:
        return []
    chunk = m.group(1)
    # Drop trailing year / numeric tokens.
    parts = re.split(r"[_-]+", chunk)
    kept: list[str] = []
    for p in parts:
        if p.isdigit() or (len(p) == 4 and p.isdigit()):
            break
        if p.casefold() in _STOP:
            if kept:
                break
            continue
        # Title-case underscore names: Mary_Kom → Mary Kom
        if p.isupper() and len(p) > 1:
            kept.append(p.title())
        elif p[:1].isupper() or p.islower():
            kept.append(p[:1].upper() + p[1:] if p.islower() else p)
        else:
            kept.append(p)
    if len(kept) < 2:
        return []
    name = " ".join(kept)
    if _looks_like_name(name):
        return [name]
    return []


def _collect_text(signals: dict[str, Any]) -> list[tuple[str, str]]:
    """Ordered (field, text) pairs from the richest person-name sources."""
    keys = (
        "alt",
        "title",
        "aria_label",
        "figcaption",
        "caption",
        "nearby_text",
        "page_title",
        "page_topic",
        "filename",
        "image_url",
    )
    out: list[tuple[str, str]] = []
    for k in keys:
        val = signals.get(k)
        if not val:
            continue
        text = str(val).strip()
        if not text:
            continue
        if k == "image_url":
            try:
                path = urlparse(text).path
                text = path.rsplit("/", 1)[-1] if path else ""
            except Exception:
                text = ""
        if text:
            out.append((k, text))
    return out


def _seed_raw(signals: dict[str, Any]) -> str:
    """Prefer explicit ``seed_person``, else ``seed``."""
    raw = signals.get("seed_person")
    if raw is None or str(raw).strip() == "":
        raw = signals.get("seed")
    return normalize_display_name(str(raw or ""))


def _seed_is_non_person_shape(seed: str) -> bool:
    """True for categories, file titles, URLs — never treat as a person."""
    if not seed:
        return True
    key = seed.casefold()
    if key.startswith("category:") or key.startswith("file:"):
        return True
    if key.startswith("category ") or key.startswith("file "):
        return True
    if "/" in seed or _URLISH_RE.search(seed):
        return True
    return False


def _discovery_source_of(signals: dict[str, Any]) -> str:
    return str(signals.get("discovery_source") or "").strip().casefold()


def _seed_explicitly_person(signals: dict[str, Any]) -> bool | None:
    """Return True/False when the caller set ``seed_is_person``; else None."""
    if "seed_is_person" not in signals:
        return None
    val = signals.get("seed_is_person")
    if val is None:
        return None
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def trusted_seed_person(signals: dict[str, Any]) -> str | None:
    """Return a seed name worth recording as ``person_names``, or None.

    Person-precise discovery (``commons_depicts`` / ``wikidata_p18`` /
    ``wikidata``) or an explicit ``seed_is_person`` flag is preferred; other
    sources fall back to ``is_plausible_person_name``. Categories, file
    titles, URLs, and non-name chrome never qualify.
    """
    seed = _seed_raw(signals)
    if not seed or _seed_is_non_person_shape(seed):
        return None

    # Lazy import: namegen imports this module at load time.
    from .namegen import is_plausible_person_name

    if not is_plausible_person_name(seed):
        return None

    explicit = _seed_explicitly_person(signals)
    if explicit is False:
        return None
    if explicit is True:
        return seed
    if _discovery_source_of(signals) in _PERSON_PRECISE_SOURCES:
        return seed
    # Non-precise source: plausibility alone is the trust gate (already passed).
    return seed


def _context_from_signals(
    signals: dict[str, Any],
    names: list[str],
    roles: list[str],
) -> str:
    """Short context string: role + a clipped caption/alt when useful."""
    bits: list[str] = []
    if roles:
        bits.append(", ".join(roles[:3]))
    for key in ("figcaption", "caption", "alt", "title", "nearby_text", "page_title"):
        val = normalize_display_name(str(signals.get(key) or ""))
        if not val or len(val) < 4:
            continue
        # Prefer text that mentions a known name or a role word.
        lower = val.casefold()
        if names and any(_case_key(n) in lower for n in names):
            bits.append(val[:160])
            break
        if any(r.casefold() in lower for r in _ROLE_PREFIXES):
            bits.append(val[:160])
            break
    if not bits:
        for key in ("figcaption", "caption", "alt"):
            val = normalize_display_name(str(signals.get(key) or ""))
            if val and len(val) >= 8:
                bits.append(val[:160])
                break
    ctx = " — ".join(dict.fromkeys(bits))  # preserve order, dedupe
    return ctx[:240] if ctx else ""


def extract_names_heuristic(signals: dict[str, Any]) -> NameExtraction:
    """Populate person_names / person_roles / context from local text only."""
    names: list[str] = []
    roles: list[str] = []

    for field_name, text in _collect_text(signals):
        if field_name in ("filename", "image_url"):
            for fn in _filename_stem_names(text):
                name, r = split_honorific_and_role(fn)
                if name and _looks_like_name(name):
                    names.append(name)
                    roles.extend(r)
            continue

        # Full-phrase role+name: "Prime Minister Narendra Modi"
        for m in _NAME_CANDIDATE_RE.finditer(text):
            raw = m.group(1)
            # Include a short left-context window for role/honorific.
            start = max(0, m.start() - 40)
            window = text[start : m.end()]
            # Prefer role-prefixed window when present.
            prefixed = None
            for role in sorted(_ROLE_PREFIXES, key=len, reverse=True):
                idx = window.casefold().rfind(role.casefold())
                if idx >= 0:
                    prefixed = window[idx:]
                    break
            if prefixed is None:
                # Honorific immediately before the name (e.g. "Dr. A. P. J. …").
                before = text[start : m.start()]
                hm = re.search(
                    r"(?:"
                    + "|".join(re.escape(h) for h in sorted(_HONORIFICS, key=len, reverse=True))
                    + r")\.?\s*$",
                    before,
                    re.IGNORECASE,
                )
                if hm:
                    prefixed = before[hm.start() :] + raw
            phrase = prefixed or raw
            name, r = split_honorific_and_role(phrase)
            if not name:
                name, r2 = split_honorific_and_role(raw)
                r = r or r2
            if name and _looks_like_name(name) and not _reject_org_context(name, text):
                names.append(name)
                roles.extend(r)

    seed_name = trusted_seed_person(signals)
    heur_names = _dedupe_keep_first(names)
    if seed_name:
        person_names = _dedupe_keep_first([seed_name] + heur_names)
        names_source = "seed+heuristic" if heur_names else "seed"
    else:
        person_names = heur_names
        names_source = "heuristic"
    person_roles = _dedupe_keep_first(roles)
    context = _context_from_signals(signals, person_names, person_roles)
    summary_json: dict[str, Any] = {
        "person_names": person_names,
        "person_roles": person_roles,
        "context": context,
        "producer": "heuristic",
    }
    if seed_name:
        summary_json["seed"] = seed_name
        summary_json["seed_trusted"] = True
        src = signals.get("discovery_source")
        if src:
            summary_json["discovery_source"] = str(src)
        summary_json["names_source"] = names_source
    return NameExtraction(
        person_names=person_names,
        person_roles=person_roles,
        context=context,
        names_source=names_source,
        summary_json=summary_json,
    )


def merge_extractions(
    heuristic: NameExtraction,
    llm: Optional[NameExtraction],
) -> NameExtraction:
    """LLM refines/merges with heuristic — never wholesale replace when both exist."""
    if llm is None:
        return heuristic
    if not heuristic.person_names and not heuristic.person_roles and not heuristic.context:
        out = NameExtraction(
            person_names=list(llm.person_names),
            person_roles=list(llm.person_roles),
            context=llm.context or "",
            names_source="llm",
            description=llm.description or "",
            summary_json=dict(llm.summary_json or {}),
        )
        out.summary_json.setdefault("producer", "llm")
        return out

    names = _dedupe_keep_first(list(heuristic.person_names) + list(llm.person_names))
    roles = _dedupe_keep_first(list(heuristic.person_roles) + list(llm.person_roles))
    # Prefer LLM context when non-empty; else heuristic.
    context = (llm.context or "").strip() or heuristic.context
    description = (llm.description or "").strip() or heuristic.description
    sj = {
        "person_names": names,
        "person_roles": roles,
        "context": context,
        "description": description,
        "producer": "merged",
        "heuristic": {
            "person_names": heuristic.person_names,
            "person_roles": heuristic.person_roles,
            "context": heuristic.context,
        },
        "llm": {
            "person_names": llm.person_names,
            "person_roles": llm.person_roles,
            "context": llm.context,
            "description": llm.description,
        },
    }
    return NameExtraction(
        person_names=names,
        person_roles=roles,
        context=context,
        names_source="merged",
        description=description,
        summary_json=sj,
    )


def parse_llm_structured(text: str) -> Optional[NameExtraction]:
    """Parse structured LLM JSON (or JSON-ish) into a NameExtraction."""
    import json

    raw = (text or "").strip()
    if not raw:
        return None
    # Strip markdown fences if present.
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    data = None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # First object via raw_decode.
        try:
            data, _ = json.JSONDecoder().raw_decode(raw)
        except Exception:
            # Fallback: treat entire reply as description only.
            return NameExtraction(
                description=raw[:240],
                names_source="llm",
                summary_json={"description": raw[:240], "producer": "llm"},
            )
    if not isinstance(data, dict):
        return NameExtraction(
            description=str(data)[:240],
            names_source="llm",
            summary_json={"description": str(data)[:240], "producer": "llm"},
        )

    def _listify(v) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [normalize_display_name(x) for x in re.split(r"[,;|/]", v) if x.strip()]
        if isinstance(v, list):
            return [normalize_display_name(str(x)) for x in v if str(x).strip()]
        return []

    names = _dedupe_keep_first(_listify(data.get("person_names") or data.get("names")))
    # Also split honorifics/roles the LLM left attached.
    cleaned_names: list[str] = []
    roles = _listify(data.get("person_roles") or data.get("roles"))
    for n in names:
        name, r = split_honorific_and_role(n)
        if name:
            cleaned_names.append(name)
        roles.extend(r)
    names = _dedupe_keep_first(cleaned_names)
    roles = _dedupe_keep_first(roles)
    context = normalize_display_name(str(data.get("context") or ""))[:240]
    description = normalize_display_name(
        str(data.get("description") or data.get("summary") or "")
    )[:240]
    return NameExtraction(
        person_names=names,
        person_roles=roles,
        context=context,
        names_source="llm",
        description=description,
        summary_json={
            "person_names": names,
            "person_roles": roles,
            "context": context,
            "description": description,
            "producer": "llm",
            "raw_keys": sorted(data.keys()),
        },
    )

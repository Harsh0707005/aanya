"""Static HTML/CSS image candidate extraction + link discovery + URL scope.

Table-driven: adding a new lazy-load attribute or source kind is one row
plus a fixture. Resolves every URL against the page base (honouring
``<base href>``); only http/https (plus decoded data: URIs) are kept.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from typing import Iterable, Optional
from urllib.parse import parse_qsl, urldefrag, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup, NavigableString, Tag

# Lazy-load attributes checked on <img> (and sometimes other elements).
# Order matters only for which attribute "wins" as the recorded match —
# we collect ALL matching attrs as separate candidates when they differ.
LAZY_ATTRS: tuple[str, ...] = (
    "data-src",
    "data-srcset",
    "data-original",
    "data-lazy",
    "data-lazy-src",
    "data-echo",
    "data-image",
    "data-bg",
    "data-background-image",
    "data-thumb",
    "data-full",
    "data-hi-res-src",
)

_TRACKING_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "fbclid",
        "gclid",
    }
)

_URL_IN_CSS = re.compile(
    r"""url\(\s*(['"]?)([^)'"]+)\1\s*\)""",
    re.IGNORECASE,
)

# Shared with Phase 2 render path — kept as a constant even though Phase 1
# only exposes render=true as a documented "not yet available" stub.
RENDER_EXTRACT_JS = r"""
(() => {
  const out = [];
  const push = (url, kind, el) => {
    if (!url) return;
    const rect = el && el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    out.push({
      url: String(url),
      kind: kind,
      alt: (el && el.getAttribute && el.getAttribute('alt')) || '',
      title: (el && el.getAttribute && el.getAttribute('title')) || '',
      ariaLabel: (el && el.getAttribute && el.getAttribute('aria-label')) || '',
      figcaption: '',
      nearbyText: ((el && el.innerText) || '').slice(0, 500),
      rect: rect ? {x:rect.x,y:rect.y,w:rect.width,h:rect.height} : null,
    });
  };
  document.querySelectorAll('img').forEach((img, i) => {
    push(img.currentSrc || img.src, 'img-rendered', img);
  });
  return out;
})()
"""


@dataclass
class ImageCandidate:
    image_url: str  # as written (or absolute after resolve); data: URIs kept as-is
    source_kind: str
    alt: str = ""
    title: str = ""
    aria_label: str = ""
    figcaption: str = ""
    caption: str = ""
    nearby_text: str = ""
    section: str = ""  # nearest heading text, when found
    width_attr: Optional[int] = None
    height_attr: Optional[int] = None
    position: Optional[int] = None
    srcset_descriptor: str = ""
    matched_attr: str = ""  # which attribute yielded this URL (lazy / img)
    # Decoded payload for data: URIs — runner hashes/stores without a fetch.
    data_bytes: Optional[bytes] = field(default=None, repr=False)


@dataclass
class ExtractionResult:
    candidates: list[ImageCandidate]
    links: list[str]  # normalised absolute http(s) page links
    page_title: str
    base_url: str
    site_name: str = ""
    page_topic: str = ""
    path_section: str = ""  # URL path segment fallback for section


def _int_attr(val) -> Optional[int]:
    if val is None:
        return None
    try:
        return int(float(str(val).strip().replace("px", "")))
    except (TypeError, ValueError):
        return None


def _collapse(text: str, limit: int = 500) -> str:
    if not text:
        return ""
    collapsed = re.sub(r"\s+", " ", text).strip()
    if len(collapsed) > limit:
        return collapsed[: limit - 1].rstrip() + "…"
    return collapsed


def normalize_url(url: str, base: str | None = None) -> Optional[str]:
    """Resolve, strip fragment, drop tracking params, lowercase scheme/host.

    Returns None for non-http(s) schemes (except we leave data: alone for
    callers that handle it separately — this helper returns None for them).
    """
    if not url or not str(url).strip():
        return None
    raw = str(url).strip()
    if raw.lower().startswith("data:"):
        return None
    if base:
        raw = urljoin(base, raw)
    raw, _frag = urldefrag(raw)
    try:
        p = urlparse(raw)
    except Exception:
        return None
    scheme = (p.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    host = (p.hostname or "").lower()
    if not host:
        return None
    # Rebuild netloc preserving non-default port.
    port = p.port
    if port and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    if p.username:
        auth = p.username
        if p.password:
            auth += f":{p.password}"
        netloc = f"{auth}@{netloc}"
    # Drop tracking query params; keep the rest (order-stable).
    q = [
        (k, v)
        for k, v in parse_qsl(p.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS
    ]
    from urllib.parse import urlencode

    query = urlencode(q, doseq=True)
    return urlunparse((scheme, netloc, p.path or "/", "", query, ""))


def _page_base(soup: BeautifulSoup, page_url: str) -> str:
    base_tag = soup.find("base", href=True)
    if base_tag and base_tag.get("href"):
        return urljoin(page_url, base_tag["href"].strip())
    return page_url


def _nearest_figcaption(el: Tag) -> str:
    fig = el.find_parent("figure")
    if not fig:
        return ""
    cap = fig.find("figcaption")
    if not cap:
        return ""
    return _collapse(cap.get_text(" ", strip=True))


def _nearest_heading(el: Tag) -> str:
    """Nearest preceding h1–h4 text for this element."""
    try:
        heading = el.find_previous(["h1", "h2", "h3", "h4"])
    except Exception:
        heading = None
    if heading is None:
        return ""
    return _collapse(heading.get_text(" ", strip=True), 200)


def _path_section(page_url: str) -> str:
    """Humanise a meaningful URL path segment (skip empty / wiki / File)."""
    try:
        path = urlparse(page_url).path or ""
    except Exception:
        return ""
    parts = [p for p in path.split("/") if p]
    skip = {"wiki", "w", "commons", "images", "static", "cdn"}
    for p in reversed(parts):
        low = p.casefold()
        if low in skip or low.startswith("file:"):
            continue
        if "." in p and len(p.rsplit(".", 1)[-1]) <= 5:
            # Likely a filename — use the stem.
            p = p.rsplit(".", 1)[0]
        text = p.replace("_", " ").replace("-", " ").strip()
        if len(text) >= 2:
            return _collapse(text, 120)
    return ""


def _page_identity(soup: BeautifulSoup, page_url: str, page_title: str) -> tuple[str, str, str]:
    """Return (site_name, page_topic, path_section)."""
    meta_map: dict[str, str] = {}
    for meta in soup.find_all("meta"):
        key = (meta.get("property") or meta.get("name") or "").strip().lower()
        content = (meta.get("content") or "").strip()
        if key and content:
            meta_map[key] = content
    site = _collapse(
        meta_map.get("og:site_name")
        or meta_map.get("application-name")
        or meta_map.get("twitter:site")
        or "",
        200,
    )
    if not site and page_title:
        # "<Article> - Site" / "<Article> | Site" convention.
        for sep in (" | ", " – ", " — ", " - "):
            if sep in page_title:
                right = page_title.rsplit(sep, 1)[-1].strip()
                if 2 <= len(right) <= 80:
                    site = right
                    break
    topic = _collapse(
        meta_map.get("og:title")
        or meta_map.get("twitter:title")
        or meta_map.get("citation_title")
        or meta_map.get("dc.title")
        or meta_map.get("DC.title")
        or page_title
        or "",
        300,
    )
    return site, topic, _path_section(page_url)


def _nearby_text(el: Tag) -> str:
    parts: list[str] = []
    # Nearest heading in the ancestor chain.
    for anc in el.parents:
        if not isinstance(anc, Tag):
            continue
        if anc.name in ("h1", "h2", "h3", "h4"):
            parts.append(anc.get_text(" ", strip=True))
            break
        heading = None
        for sib in anc.previous_siblings:
            if isinstance(sib, Tag) and sib.name in ("h1", "h2", "h3", "h4"):
                heading = sib
                break
        if heading is not None:
            parts.append(heading.get_text(" ", strip=True))
            break
        if anc.name in ("body", "html"):
            break
    # Parent block text (excluding the element's own subtree noise).
    parent = el.parent
    if isinstance(parent, Tag):
        chunks = []
        for child in parent.children:
            if child is el:
                continue
            if isinstance(child, NavigableString):
                t = str(child).strip()
                if t:
                    chunks.append(t)
            elif isinstance(child, Tag) and child.name not in (
                "script",
                "style",
                "noscript",
            ):
                t = child.get_text(" ", strip=True)
                if t:
                    chunks.append(t)
        if chunks:
            parts.append(" ".join(chunks))
    return _collapse(" ".join(parts))


def _parse_srcset(srcset: str) -> list[tuple[str, str]]:
    """Return (url, descriptor) pairs; empty descriptor = '1x'/default."""
    out: list[tuple[str, str]] = []
    if not srcset:
        return out
    for part in srcset.split(","):
        part = part.strip()
        if not part:
            continue
        bits = part.split()
        url = bits[0]
        desc = " ".join(bits[1:]) if len(bits) > 1 else ""
        out.append((url, desc))
    return out


def _srcset_width(desc: str) -> float:
    """Score a srcset descriptor so we can pick the LARGEST candidate."""
    if not desc:
        return 1.0
    m = re.search(r"([\d.]+)w", desc)
    if m:
        return float(m.group(1))
    m = re.search(r"([\d.]+)x", desc)
    if m:
        return float(m.group(1)) * 1000  # density beats bare default
    return 1.0


def pick_largest_srcset(srcset: str) -> tuple[str, str]:
    pairs = _parse_srcset(srcset)
    if not pairs:
        return "", ""
    best = max(pairs, key=lambda p: _srcset_width(p[1]))
    return best


def _decode_data_uri(uri: str, max_bytes: int = 5_000_000) -> Optional[bytes]:
    if not uri.lower().startswith("data:"):
        return None
    try:
        header, _, payload = uri.partition(",")
        if not _:
            return None
        if ";base64" in header.lower():
            raw = base64.b64decode(payload, validate=False)
        else:
            from urllib.parse import unquote_to_bytes

            raw = unquote_to_bytes(payload)
        if len(raw) > max_bytes:
            return None
        return raw
    except Exception:
        return None


def _css_urls(css_text: str) -> list[str]:
    """Extract url(...) targets from CSS.

    Prefer tinycss2 (handles escapes / quotes correctly); fall back to the
    regex if tinycss2 is unavailable for any reason.
    """
    if not css_text:
        return []
    try:
        import tinycss2

        urls: list[str] = []
        for token in tinycss2.parse_stylesheet(css_text, skip_comments=True, skip_whitespace=True):
            # Walk declaration values looking for url tokens.
            content = getattr(token, "content", None)
            if content is None and hasattr(token, "prelude"):
                # at-rule — still scan prelude + content for urls
                for part in list(token.prelude or []) + list(getattr(token, "content", None) or []):
                    if getattr(part, "type", None) == "url":
                        urls.append(part.value)
                    elif getattr(part, "type", None) == "function" and part.name == "url":
                        for arg in part.arguments:
                            if getattr(arg, "type", None) in ("string", "url"):
                                urls.append(arg.value)
            if getattr(token, "type", None) == "qualified-rule":
                for decl in tinycss2.parse_declaration_list(token.content or []):
                    for component in getattr(decl, "value", []) or []:
                        if getattr(component, "type", None) == "url":
                            urls.append(component.value)
                        elif (
                            getattr(component, "type", None) == "function"
                            and component.name == "url"
                        ):
                            for arg in component.arguments:
                                if getattr(arg, "type", None) in ("string", "url"):
                                    urls.append(arg.value)
        if urls:
            return urls
    except Exception:
        pass
    return [m.group(2).strip() for m in _URL_IN_CSS.finditer(css_text or "")]


def _add_candidate(
    bag: list[ImageCandidate],
    *,
    url: str,
    base: str,
    kind: str,
    position: int,
    el: Tag | None = None,
    srcset_descriptor: str = "",
    matched_attr: str = "",
    allow_data: bool = True,
) -> None:
    if not url:
        return
    data_bytes = None
    image_url = url.strip()
    if image_url.lower().startswith("data:"):
        if not allow_data:
            return
        data_bytes = _decode_data_uri(image_url)
        if data_bytes is None:
            return
        resolved = image_url  # keep as written for occurrence.image_url
    else:
        resolved = normalize_url(image_url, base)
        if not resolved:
            return
        image_url = resolved
    alt = title = aria = fig = nearby = section = ""
    w = h = None
    if el is not None:
        alt = (el.get("alt") or "") if el.has_attr("alt") else ""
        title = (el.get("title") or "") if el.has_attr("title") else ""
        aria = (el.get("aria-label") or "") if el.has_attr("aria-label") else ""
        fig = _nearest_figcaption(el)
        nearby = _nearby_text(el)
        section = _nearest_heading(el)
        w = _int_attr(el.get("width"))
        h = _int_attr(el.get("height"))
    bag.append(
        ImageCandidate(
            image_url=image_url,
            source_kind=kind,
            alt=_collapse(alt, 500),
            title=_collapse(title, 300),
            aria_label=_collapse(aria, 300),
            figcaption=fig,
            caption=fig,
            nearby_text=nearby,
            section=section,
            width_attr=w,
            height_attr=h,
            position=position,
            srcset_descriptor=srcset_descriptor,
            matched_attr=matched_attr,
            data_bytes=data_bytes,
        )
    )


def extract_images(
    html: str,
    page_url: str,
    *,
    linked_css: Iterable[tuple[str, str]] | None = None,
) -> ExtractionResult:
    """Extract every image candidate from HTML (+ optional linked CSS texts).

    ``linked_css`` is an iterable of ``(stylesheet_url, css_text)`` already
    fetched by the caller (capped at 5 per page upstream).
    """
    soup = BeautifulSoup(html or "", "lxml")
    base = _page_base(soup, page_url)
    title_el = soup.find("title")
    page_title = _collapse(title_el.get_text(" ", strip=True) if title_el else "", 300)
    site_name, page_topic, path_section = _page_identity(soup, page_url, page_title)
    bag: list[ImageCandidate] = []
    pos = 0

    # ── <img> + srcset + lazy attrs ──────────────────────────────────
    for img in soup.find_all("img"):
        pos += 1
        src = (img.get("src") or "").strip()
        if src:
            kind = "data-uri" if src.lower().startswith("data:") else "img"
            _add_candidate(
                bag, url=src, base=base, kind=kind, position=pos, el=img, matched_attr="src"
            )
        srcset = (img.get("srcset") or "").strip()
        if srcset:
            url, desc = pick_largest_srcset(srcset)
            _add_candidate(
                bag,
                url=url,
                base=base,
                kind="img-srcset",
                position=pos,
                el=img,
                srcset_descriptor=desc,
                matched_attr="srcset",
            )
        for attr in LAZY_ATTRS:
            val = (img.get(attr) or "").strip()
            if not val:
                continue
            if "srcset" in attr:
                url, desc = pick_largest_srcset(val)
                _add_candidate(
                    bag,
                    url=url,
                    base=base,
                    kind="lazy-data-srcset",
                    position=pos,
                    el=img,
                    srcset_descriptor=desc,
                    matched_attr=attr,
                )
            else:
                _add_candidate(
                    bag,
                    url=val,
                    base=base,
                    kind="lazy-data-src",
                    position=pos,
                    el=img,
                    matched_attr=attr,
                )

    # ── <picture><source srcset> + img fallback already covered ──────
    for picture in soup.find_all("picture"):
        # recursive=True: lxml (and some HTML5 parsers) nest sibling <source>
        # tags inside each other when they are written without explicit
        # closers — recursive=False would miss every source after the first.
        for source in picture.find_all("source"):
            pos += 1
            ss = (source.get("srcset") or "").strip()
            if not ss:
                continue
            # All sources in document order (not just largest) — each is a
            # distinct media-conditioned candidate the site authored.
            for url, desc in _parse_srcset(ss):
                _add_candidate(
                    bag,
                    url=url,
                    base=base,
                    kind="picture-source",
                    position=pos,
                    el=source,
                    srcset_descriptor=desc,
                    matched_attr="srcset",
                )

    # ── <link rel=image_src> + favicons / preload-as-image ───────────
    for link in soup.find_all("link", href=True):
        rel = " ".join(link.get("rel") or []).lower()
        href = link["href"].strip()
        as_attr = (link.get("as") or "").lower()
        pos += 1
        if "image_src" in rel:
            _add_candidate(
                bag, url=href, base=base, kind="link-image_src", position=pos, el=link, matched_attr="href"
            )
        elif "apple-touch-icon" in rel:
            _add_candidate(
                bag, url=href, base=base, kind="apple-touch-icon", position=pos, el=link, matched_attr="href"
            )
        elif "icon" in rel or "shortcut icon" in rel or "mask-icon" in rel:
            _add_candidate(
                bag, url=href, base=base, kind="favicon", position=pos, el=link, matched_attr="href"
            )
        elif "preload" in rel and as_attr == "image":
            _add_candidate(
                bag, url=href, base=base, kind="favicon", position=pos, el=link, matched_attr="href"
            )

    # ── og:image / twitter:image family ──────────────────────────────
    meta_map: dict[str, str] = {}
    for meta in soup.find_all("meta"):
        key = (meta.get("property") or meta.get("name") or "").strip().lower()
        content = (meta.get("content") or "").strip()
        if key and content:
            meta_map[key] = content
    for key, kind in (
        ("og:image", "og-image"),
        ("og:image:secure_url", "og-image"),
        ("twitter:image", "twitter-image"),
        ("twitter:image:src", "twitter-image"),
    ):
        if key in meta_map:
            pos += 1
            alt = meta_map.get("og:image:alt") or meta_map.get("twitter:image:alt") or ""
            w = _int_attr(meta_map.get("og:image:width"))
            h = _int_attr(meta_map.get("og:image:height"))
            cand_url = meta_map[key]
            resolved = normalize_url(cand_url, base)
            if resolved:
                bag.append(
                    ImageCandidate(
                        image_url=resolved,
                        source_kind=kind,
                        alt=_collapse(alt, 500),
                        width_attr=w,
                        height_attr=h,
                        position=pos,
                        matched_attr=key,
                    )
                )

    # ── inline style="" background-image ─────────────────────────────
    for el in soup.find_all(style=True):
        style = el.get("style") or ""
        for u in _css_urls(style):
            pos += 1
            _add_candidate(
                bag,
                url=u,
                base=base,
                kind="inline-style-bg",
                position=pos,
                el=el,
                matched_attr="style",
            )

    # ── <style> blocks ───────────────────────────────────────────────
    for style_tag in soup.find_all("style"):
        css = style_tag.string or style_tag.get_text() or ""
        for u in _css_urls(css):
            pos += 1
            _add_candidate(
                bag, url=u, base=base, kind="css-background", position=pos, matched_attr="style"
            )

    # ── linked stylesheets (already fetched by caller) ───────────────
    for sheet_url, css_text in linked_css or ():
        sheet_base = sheet_url or base
        for u in _css_urls(css_text or ""):
            pos += 1
            _add_candidate(
                bag,
                url=u,
                base=sheet_base,
                kind="css-background",
                position=pos,
                matched_attr="stylesheet",
            )

    # ── <noscript> fallbacks (re-parse inner HTML) ───────────────────
    for noscript in soup.find_all("noscript"):
        inner = noscript.decode_contents() if hasattr(noscript, "decode_contents") else str(noscript)
        if "<img" not in inner.lower() and "background" not in inner.lower():
            continue
        sub = extract_images(inner, base)
        for c in sub.candidates:
            pos += 1
            c.position = pos
            c.source_kind = c.source_kind  # keep original kind; it's still an img etc.
            bag.append(c)

    # ── inline <svg> with explicit size or viewBox ───────────────────
    for svg in soup.find_all("svg"):
        has_size = svg.has_attr("width") or svg.has_attr("height") or svg.has_attr("viewbox") or svg.has_attr("viewBox")
        if not has_size:
            continue
        pos += 1
        # Serialise the element itself as the "bytes" payload.
        try:
            svg_bytes = str(svg).encode("utf-8")
        except Exception:
            continue
        bag.append(
            ImageCandidate(
                image_url=f"inline-svg:{pos}",
                source_kind="inline-svg",
                position=pos,
                width_attr=_int_attr(svg.get("width")),
                height_attr=_int_attr(svg.get("height")),
                data_bytes=svg_bytes,
                matched_attr="svg",
            )
        )

    # ── <video poster> + <source> inside <video> ─────────────────────
    for video in soup.find_all("video"):
        poster = (video.get("poster") or "").strip()
        if poster:
            pos += 1
            _add_candidate(
                bag, url=poster, base=base, kind="video-poster", position=pos, el=video, matched_attr="poster"
            )
        for source in video.find_all("source", src=True):
            # Only treat clearly-image sources; skip media streams.
            src = source["src"].strip()
            lower = src.lower()
            if any(lower.endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".avif")):
                pos += 1
                _add_candidate(
                    bag, url=src, base=base, kind="video-poster", position=pos, el=source, matched_attr="src"
                )

    links = extract_links(soup, base)
    return ExtractionResult(
        candidates=bag,
        links=links,
        page_title=page_title,
        base_url=base,
        site_name=site_name,
        page_topic=page_topic,
        path_section=path_section,
    )


def extract_links(soup_or_html, base: str) -> list[str]:
    """``a[href]`` + ``area[href]``, normalised; ``rel=nofollow`` skipped."""
    if isinstance(soup_or_html, BeautifulSoup):
        soup = soup_or_html
    else:
        soup = BeautifulSoup(soup_or_html or "", "lxml")
    out: list[str] = []
    seen: set[str] = set()
    for tag in soup.find_all(["a", "area"], href=True):
        rel = " ".join(tag.get("rel") or []).lower()
        if "nofollow" in rel.split() or "nofollow" in rel:
            continue
        n = normalize_url(tag["href"], base)
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def stylesheet_hrefs(html: str, page_url: str, limit: int = 5) -> list[str]:
    soup = BeautifulSoup(html or "", "lxml")
    base = _page_base(soup, page_url)
    out: list[str] = []
    for link in soup.find_all("link", href=True):
        rel = " ".join(link.get("rel") or []).lower()
        if "stylesheet" not in rel:
            continue
        n = normalize_url(link["href"], base)
        if n and n not in out:
            out.append(n)
        if len(out) >= limit:
            break
    return out


# ── Crawl scope ──────────────────────────────────────────────────────

# Default exclusions for open-web crawl: keep the frontier page-like and
# avoid obviously side-effecting / auth / cart / admin paths.
OPEN_SCOPE_DEFAULT_EXCLUDE = (
    r"\.(jpe?g|png|gif|webp|avif|bmp|tiff?|svg|ico|css|js|mjs|json|xml|rss|"
    r"pdf|zip|gz|tgz|tar|rar|7z|mp4|webm|mov|avi|mp3|wav|ogg|woff2?|ttf|otf|"
    r"eot|exe|dmg|apk|iso|bin|csv|xlsx?|docx?|pptx?)([?#]|$)"
    r"|/(log-?in|sign-?in|sign-?up|log-?out|sign-?out|register|password|reset|"
    r"my-?account|cart|checkout|basket|payment|billing|subscribe|unsubscribe|"
    r"wp-admin|wp-login|admin|edit|delete|remove|share|report|flag|comment|"
    r"reply)([/?=._-]|$)"
)

_OPEN_SCOPE_ALIASES = frozenset({"open", "web", "openweb", "any"})


def default_open_exclude_pattern() -> str:
    """Env override, else ``OPEN_SCOPE_DEFAULT_EXCLUDE``."""
    import os

    raw = os.environ.get("IMAGE_HARVEST_OPEN_EXCLUDE_PATTERN")
    if raw is not None and raw.strip() != "":
        return raw
    return OPEN_SCOPE_DEFAULT_EXCLUDE


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def _registrable(host: str) -> str:
    """Cheap eTLD+1 approximation — last two labels (good enough for scope)."""
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return host
    return ".".join(parts[-2:])


def in_scope(
    url: str,
    *,
    seed: str,
    scope: str = "page",
    include_pattern: str | None = None,
    exclude_pattern: str | None = None,
) -> bool:
    """Whether ``url`` may be enqueued under the given scope mode.

    Scope ``open`` (aliases: ``web``, ``openweb``, ``any``) ignores the seed
    host by design — any normalised http(s) URL is in scope unless
    ``exclude_pattern`` matches. All other modes still anchor to the seed.
    """
    scope = (scope or "page").lower()
    if scope in _OPEN_SCOPE_ALIASES:
        scope = "open"
    n = normalize_url(url)
    if not n:
        return False
    if exclude_pattern and re.search(exclude_pattern, n):
        return False
    seed_n = normalize_url(seed) or seed
    if scope == "open":
        return True
    if scope == "page":
        return False  # page mode never follows
    if scope == "list":
        if _host(n) != _host(seed_n):
            return False
        if not include_pattern:
            return False
        return re.search(include_pattern, n) is not None
    if scope == "host":
        return _host(n) == _host(seed_n)
    if scope == "subdomains":
        return _registrable(_host(n)) == _registrable(_host(seed_n))
    if scope == "path":
        if _host(n) != _host(seed_n):
            return False
        seed_path = urlparse(seed_n).path or "/"
        # Treat the seed path as a prefix; ensure directory boundary.
        if not seed_path.endswith("/"):
            # If seed is a file-like path, use its directory.
            if "." in seed_path.rsplit("/", 1)[-1]:
                seed_path = seed_path.rsplit("/", 1)[0] + "/"
            else:
                seed_path = seed_path + "/"
        path = urlparse(n).path or "/"
        return path.startswith(seed_path) or path == seed_path.rstrip("/")
    return False

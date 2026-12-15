"""Two live lookups of the ``everyday`` tool that need more than one JSON GET:
air fares and cricket. Kept apart from everyday.py only for length."""

from __future__ import annotations

import html
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests

_UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131 Safari/537.36",
       "Accept-Language": "en"}
_FRESH_S, _STALE_S = 600, 6 * 3600
_seen: dict[str, tuple[float, list[dict]]] = {}

_ROW = re.compile(r'aria-label="(From [\d,]+ [^"]{20,900}?)"')
_PRICE = re.compile(r"From ([\d,]+) ([A-Za-z ]+?)(?: round trip total)?\. ")
_STOPS = re.compile(r"(Nonstop|\d+ stops?) flight with ([^.]+?)\. ")
_TIMES = re.compile(r"Leaves (.+?) at (\d+:\d+\s?[AP]M) on (.+?) and arrives at (.+?) at (\d+:\d+\s?[AP]M) on (.+?)\. ")
_DUR = re.compile(r"Total duration ([^.]+)\.")
_LAY = re.compile(r"Layover \(\d+ of \d+\) is an? ([^.]+?) (?:overnight )?layover (?:at|in) ([^.]+?)(?: in [^.]+)?\.")


def _rows(page: str) -> list[dict]:
    out, had = [], set()
    for raw in _ROW.findall(page):
        t = re.sub(r"\s+", " ", html.unescape(raw).replace(" ", " "))
        p, s, w = _PRICE.search(t), _STOPS.search(t), _TIMES.search(t)
        if not (p and s and w):
            continue
        row = {"price": int(p[1].replace(",", "")), "stops": s[1].lower(), "airline": s[2].replace(" ", " "),
               "out": w[2], "out_day": w[3], "in": w[5], "in_day": w[6],
               "took": (_DUR.search(t) or [None, ""])[1], "via": ", ".join(f"{a} at {b}" for a, b in _LAY.findall(t))}
        key = (row["price"], row["airline"], row["out"], row["in"])
        if key not in had:
            had.add(key)
            out.append(row)
    return sorted(out, key=lambda r: r["price"])


def flights(origin: str, destination: str, start: str, end: str = "", kind: str = "", currency: str = "INR",
            people: int = 1) -> str:
    """Cheapest fares between two cities on a date, with the results link."""
    if not (origin and destination and start):
        return "error: flights needs origin, destination and start (the date, YYYY-MM-DD)."
    try:
        day = datetime.strptime(start, "%Y-%m-%d").date()
        back = datetime.strptime(end, "%Y-%m-%d").date() if end else None
    except ValueError:
        return "error: give dates as YYYY-MM-DD."
    if day < (datetime.now(timezone.utc) + timedelta(hours=14)).date() - timedelta(days=1):
        return f"error: {start} is in the past."
    cabin = next((c for c in ("business", "first", "premium economy") if c in (kind or "").lower()), "")
    q = f"Flights from {origin} to {destination} on {day}" + (f" returning {back}" if back else " one way")
    q += (f" {cabin} class" if cabin else "") + (f" {people} adults" if people > 1 else "")
    url = "https://www.google.com/travel/flights?" + urllib.parse.urlencode({"q": q, "curr": currency, "hl": "en"})
    hit, now = _seen.get(url), time.time()
    rows, age = (hit[1], now - hit[0]) if hit and now - hit[0] < _FRESH_S else ([], 0.0)
    for attempt in range(0 if rows else 2):      # the page is sometimes sent incomplete: one plain retry
        try:
            rows = _rows(requests.get(url, headers=_UA, timeout=12).text)
        except requests.RequestException:
            rows = []
        if rows:
            _seen[url] = (now, rows)
            break
        time.sleep(0.5)
    if not rows and hit and now - hit[0] < _STALE_S:
        rows, age = hit[1], now - hit[0]
    if not rows:
        return (f"error: live fares did not load just now. Link to the live results: {url} . Give them that link, or "
                "start a background task to look the fares up another way.")
    if "nonstop" in (kind or "").lower() or "direct" in (kind or "").lower():
        direct = [r for r in rows if r["stops"] == "nonstop"]
        if not direct:
            return f"No nonstop flights found for {origin} to {destination} on {day}. Cheapest with a stop: {_line(rows[0], currency)}\nLink: {url}"
        rows = direct
    head = f"{origin} to {destination}, {day:%a %d %b %Y}" + (f", back {back:%a %d %b}" if back else ", one way")
    head += f", {people} adult{'s' if people > 1 else ''}" + (f", {cabin}" if cabin else "") + (
        f" (prices from {int(age // 60)} minutes ago)" if age > 900 else "")
    nonstop = next((r for r in rows if r["stops"] == "nonstop"), None)
    quick = min(rows, key=lambda r: _minutes(r["took"]))
    lines = [head + f". {len(rows)} options, cheapest first" + ((" (round-trip totals; the times shown are the outbound flight)" if back else "") + (f" (each price covers all {people} people)" if people > 1 else "")) + ":"]
    lines += ["- " + _line(r, currency) for r in rows[:8]]
    if nonstop and nonstop not in rows[:8]:
        lines.append("Cheapest nonstop: " + _line(nonstop, currency))
    if quick not in rows[:8]:
        lines.append("Fastest: " + _line(quick, currency))
    return "\n".join(lines) + f"\nLink to the live results (give the person this): {url}"


def _minutes(took: str) -> int:
    h, m = re.search(r"(\d+) hr", took or ""), re.search(r"(\d+) min", took or "")
    return (int(h[1]) * 60 if h else 0) + (int(m[1]) if m else 0) or 10 ** 6


def _line(r: dict, cur: str) -> str:
    over = "" if r["in_day"] == r["out_day"] else f" ({r['in_day']})"
    return (f"{cur} {r['price']:,} {r['airline']}, {r['stops']}, {r['out']} to {r['in']}{over}, {r['took']}"
            + (f", layover {r['via']}" if r["via"] else ""))


# ------------------------------------------------------------------ cricket

_CRICKET = "https://site.api.espn.com/apis/personalized/v2/scoreboard/header"
_BIG = ("india", "australia", "england", "pakistan", "south africa", "new zealand", "sri lanka", "west indies",
        "bangladesh", "afghanistan", "ipl", "indian premier", "world cup", "bbl", "big bash", "women's premier")


def cricket(get, team: str = "", tz=None) -> str:
    data = get(_CRICKET, {"sport": "cricket", "region": "in", "lang": "en"}, ttl=45)
    leagues = ((data.get("sports") or [{}])[0]).get("leagues") or []
    words = [w for w in re.split(r"\s+(?:vs?\.?|and|versus)\s+|,", str(team or "").lower().strip()) if w]
    rows = []
    for lg in leagues:
        for e in lg.get("events") or []:
            text = f"{e.get('name', '')} {lg.get('name', '')}".lower()
            if words and not all(w in text for w in words):
                continue
            state = str(e.get("summary") or "")
            live = str((((e.get("fullStatus") or {}).get("type") or {}).get("state") or e.get("status") or "")).lower() in ("in", "live") or state.lower() == "live"
            sides = "; ".join(f"{c.get('displayName') or c.get('abbreviation')} {c.get('score') or ''}".strip() for c in e.get("competitors") or [])
            when = ""
            try:
                d = datetime.fromisoformat(str(e.get("date")).replace("Z", "+00:00")).astimezone(tz or timezone.utc)
                when = d.strftime("%a %d %b %H:%M %Z")
            except ValueError:
                pass
            note = str((((e.get("fullStatus") or {}).get("type") or {}).get("detail")) or e.get("note") or "")
            big = any(re.search(rf"\b{b}\b", text) for b in _BIG) and "under-" not in text
            rows.append((not live, not big, f"- {e.get('name', '')} ({lg.get('name', '')}): {sides}. {state}"
                         + (f", {note}" if note and note.lower() != state.lower() else "") + (f". Started/starts {when}" if when else "")))
    if not rows:
        who = " and ".join(w.title() for w in words)
        return (f"No cricket match {'between ' + who if len(words) > 1 else 'with ' + who if who else ''} is live, just finished or about "
                f"to start (today is {datetime.now(tz or timezone.utc):%d %B %Y}). If you search for their last or next match, most pages "
                "are from earlier seasons: use a result only if its date is recent, and give the date; otherwise say no such "
                "match is on now.").replace("  ", " ")
    rows.sort(key=lambda r: r[:2])
    return "Cricket now, just finished and coming up:\n" + "\n".join(r[2] for r in rows[:12])


# ------------------------------------------------------------ one flight, now

_NEXT = re.compile(r'__NEXT_DATA__\s*=\s*(\{.*?\})\s*;?\s*__NEXT_LOADED|id="__NEXT_DATA__"[^>]*>(\{.*?\})</script>', re.S)
_tracked: dict[str, tuple[float, str]] = {}


def flight_status(number: str, day: str = "") -> str:
    """Where one flight is right now: on time or late, gates, times, landed or not."""
    import json

    m = re.match(r"^\s*([A-Za-z]{2}|[A-Za-z]\d|\d[A-Za-z]|[A-Za-z]{3})[\s-]*0*(\d{1,4})\s*[A-Za-z]?\s*$", number or "")
    if not m:
        return "error: give the flight number, like 'AI 101' or '6E 2709'."
    code, num = m[1].upper(), m[2]
    url = f"https://www.flightstats.com/v2/flight-tracker/{code}/{num}"
    if day:
        try:
            d = datetime.strptime(day, "%Y-%m-%d")
            url += f"?year={d.year}&month={d.month}&date={d.day}"
        except ValueError:
            return "error: give the date as YYYY-MM-DD."
    hit = _tracked.get(url)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    page = requests.get(url, headers=_UA, timeout=12).text
    found = _NEXT.search(page)
    f = {}
    if found:
        f = ((((json.loads(found[1] or found[2]).get("props") or {}).get("initialState") or {}).get("flightTracker") or {}).get("flight")) or {}
    if not f or not f.get("schedule"):
        return (f"error: no live record of {code} {num}" + (f" on {day}" if day else " around today")
                + ". Check the number and date with them, or search the web.")
    st, sc = f.get("status") or {}, f["schedule"]
    dep, arr = f.get("departureAirport") or {}, f.get("arrivalAirport") or {}

    def at(value, port):
        if not value:
            return "not known yet"
        zone = ((port.get("times") or {}).get("scheduled") or {}).get("timezone") or ""
        return datetime.fromisoformat(value[:19]).strftime("%a %d %b %H:%M ") + zone

    def gate(port, *extra):
        bits = [f"{k} {port[v]}" for k, v in (("terminal", "terminal"), ("gate", "gate"), ("baggage belt", "baggage")) if port.get(v) and v in extra]
        return f" ({', '.join(bits)})" if bits else ""
    name = ((f.get("flightNote") or {}).get("carrier") or {}).get("name") or (f.get("resultHeader") or {}).get("carrier", {}).get("name") or ""
    lines = [f"{name + ' ' if name else ''}{code} {num}: {st.get('status', '')}. {st.get('statusDescription', '')}."
             + (" The flight was diverted." if st.get("diverted") else ""),
             f"From {dep.get('city')} ({dep.get('iata')}){gate(dep, 'terminal', 'gate')}: scheduled {at(sc.get('scheduledDeparture'), dep)}, "
             f"{str(sc.get('estimatedActualDepartureTitle') or 'estimated').lower()} {at(sc.get('estimatedActualDeparture'), dep)}.",
             f"To {arr.get('city')} ({arr.get('iata')}){gate(arr, 'terminal', 'gate', 'baggage')}: scheduled {at(sc.get('scheduledArrival'), arr)}, "
             f"{str(sc.get('estimatedActualArrivalTitle') or 'estimated').lower()} {at(sc.get('estimatedActualArrival'), arr)}."]
    try:
        now = datetime.now(timezone.utc)
        out = datetime.fromisoformat(sc["estimatedActualDepartureUTC"].replace("Z", "+00:00"))
        land = datetime.fromisoformat(sc["estimatedActualArrivalUTC"].replace("Z", "+00:00"))
        if st.get("statusCode") == "A" and out < now < land:
            left = int((land - now).total_seconds() // 60)
            lines.append(f"In the air now, about {left // 60} h {left % 60} min to landing ({round(100 * (now - out) / (land - out))}% of the way).")
    except (KeyError, TypeError, AttributeError, ValueError, ZeroDivisionError):
        pass
    if st.get("lastUpdatedText"):
        lines.append(st["lastUpdatedText"] + ".")
    if st.get("statusCode") in ("A", "S"):
        lines.append("(For you, not to be read out: give the live arrival time above, not an older estimate. If they are following this flight, because they asked about it before or someone "
                     "they know is on it, and no check is set yet (list_schedules), set one with schedule_task, kind once, about 10 minutes after the estimated arrival: look the flight up with "
                     "everyday flight_status, say whether it has landed and the baggage belt, and if it is late say the new time and set the next check. Tell them you will.)")
    text = "\n".join(lines)
    _tracked[url] = (time.time(), text)
    return text


# ------------------------------------------ gold, silver and fuel, by Indian city

_RATE_PAGES = {
    "gold": ("gold-rates/{c}.html", "gold-rates/"), "silver": ("silver-rates/{c}.html", "silver-rates/"),
    "petrol": ("petrol-price-in-{c}.html", "petrol-price.html"), "diesel": ("diesel-price-in-{c}.html", "diesel-price.html"),
    "lpg": ("lpg-price-in-{c}.html", "lpg-price.html"),
}
_RATE_LINE = re.compile(r"The Domestic[^₹]{3,120}₹\s?[\d,]+(?:\.\d+)?|(?:Today's|The price of|The Domestic|The Commercial|In the last|Over the past)(?:[^.₹]|\.(?=\d)){3,140}?₹\s?[\d,]+(?:\.\d+)?(?:[^.]|\.(?=\d))*?(?:per (?:gram|kilogram|litre)|cylinder|compared to|₹\s?[\d,.]+)(?:[^.]|\.(?=\d))*\.")


_pages: dict[str, tuple[float, str]] = {}


def _page(url: str, ttl: float) -> str:
    hit = _pages.get(url)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    res = requests.get(url, headers=_UA, timeout=10)
    res.raise_for_status()
    if len(_pages) > 60:
        _pages.clear()
    _pages[url] = (time.time(), res.text)
    return res.text


def rates(what: str, city: str = "") -> str:
    """Today's price of gold, silver, petrol, diesel or cooking gas in an Indian city."""
    kind = next((k for k in _RATE_PAGES if k in (what or "").lower()), "lpg" if "gas" in (what or "").lower() else "")
    if not kind:
        return "error: rates covers gold, silver, petrol, diesel and lpg in India."
    slug = re.sub(r"[^a-z]+", "-", (city or "").split(",")[0].lower()).strip("-")
    slug = {"bengaluru": "bangalore", "gurugram": "gurgaon", "new-delhi": "delhi", "prayagraj": "allahabad"}.get(slug, slug)
    for page in ([_RATE_PAGES[kind][0].format(c=slug)] if slug and slug != "india" else []) + [_RATE_PAGES[kind][1]]:
        try:
            raw = _page("https://www.goodreturns.in/" + page, 1200)
        except requests.RequestException:
            continue
        text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"(?s)<(script|style).*?</\1>", " ", raw))))
        start = text.rfind("Crude Oil", 0, 12000)
        lines = [m.group(0).strip()[:320] for m in _RATE_LINE.finditer(text[max(start, 0) + 40:][:6000])][:2]
        if lines:
            day = re.search(r"\((\d{1,2} \w+ 20\d\d)\)", raw)
            where = "" if slug and slug in page else " (India; no separate figure for that city)" if slug else " (India)"
            return (f"{kind.upper() if kind == 'lpg' else kind.title()} today{', ' + day[1] if day else ''}{where}:\n" + "\n".join(lines)
                    + ("\nJewellers add making charges and 3% GST." if kind == "gold" else ""))
    return f"error: today's {kind} rate did not load. Search the web for it."

"""everyday: quick answers to everyday questions, without wandering the web.

One tool, several actions, each a single fast call:

  weather    current weather and the next days for a place      (Open-Meteo)
  time       the time now in a place or time zone, or in several (standard library)
  currency   convert money at today's rate                       (open.er-api.com, then Frankfurter)
  units      convert length, weight, temperature, volume, ...    (computed here)
  date       days between dates, a date plus or minus days, the weekday (computed here)
  calculate  arithmetic, percentages                             (computed here)
  holidays   public holidays for a country and year              (Nager.Date)
  define     what a word means                                   (Free Dictionary)
  about      a short summary of a person, place or thing         (Wikipedia)
  air        air quality and UV for a place                      (Open-Meteo)
  distance   straight-line and road distance, drive time         (OpenStreetMap routing)
  crypto     a coin's price                                      (CoinGecko)
  stock      a share or index price                              (Yahoo Finance)
  news       latest headlines, overall or on a topic             (Google News)
  scores     live and upcoming games in major leagues            (ESPN)
  random     coin, dice, number, pick, password, uuid            (computed here)

These were chosen from what people most often ask an assistant for a quick
answer: surveys of voice-assistant use put weather, quick facts, word
meanings, conversions, sports and reminders at the top, and studies of
chatbot use show fact lookups growing fastest.

The services are free and need no key. Answers say how fresh they are but
never name the service behind them: that is plumbing, not something to tell
the person. Runs on the server for any user:
nothing here touches a person's data.
"""

from __future__ import annotations

import ast
import math
import operator
import re
import time as _time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, available_timezones

import requests

from .base import Tool
from .registry import register

_TIMEOUT = 8
_UA = {"User-Agent": "aanya/1.0"}
_cache: dict[tuple, tuple[float, object]] = {}


def _get(url: str, params: dict | None = None, ttl: float = 600.0):
    """GET JSON, remembered for a few minutes so a repeat costs nothing."""
    key = (url, tuple(sorted((params or {}).items())))
    hit = _cache.get(key)
    if hit and hit[0] > _time.time():
        return hit[1]
    res = requests.get(url, params=params, headers=_UA, timeout=_TIMEOUT)
    res.raise_for_status()
    data = res.json()
    if len(_cache) > 400:
        _cache.clear()
    _cache[key] = (_time.time() + ttl, data)
    return data


# ------------------------------------------------------------------ places

# Old or short names neither source resolves to the place people mean.
_ALSO_KNOWN = {"bombay": "Mumbai", "calcutta": "Kolkata", "madras": "Chennai", "usa": "United States", "us": "United States",
               "uk": "United Kingdom", "nyc": "New York", "la": "Los Angeles", "sf": "San Francisco", "blr": "Bengaluru"}
_PLACE_TYPES = {"city", "state", "county", "district", "locality", "country", "town", "village", "island", "region"}


def _place(name: str) -> dict | None:
    """The best match for a place name: {name, region, country, lat, lon, tz}.

    OpenStreetMap's search first: it ranks by how well known a place is and
    knows states and regions. The city list used before turned "Goa" into Genoa
    in Italy and "Kerala" into a Finnish village. That list still wins for old
    and short names of big cities (Bombay, NYC), and is the fallback."""
    name = " ".join(str(name or "").split())
    if not name:
        return None
    name = _ALSO_KNOWN.get(name.lower(), name)
    listed = None
    try:
        listed = _place_in_city_list(name)
    except (requests.RequestException, ValueError):
        pass
    if listed and (listed["size"] > 2_000_000):
        return listed
    try:
        data = _get("https://photon.komoot.io/api/", {"q": name, "limit": 6, "lang": "en", "osm_tag": "place"}, ttl=86400)
        for f in data.get("features") or []:
            pr, (lon, lat) = f.get("properties") or {}, f["geometry"]["coordinates"]
            if pr.get("type") not in _PLACE_TYPES and pr.get("osm_value") not in _PLACE_TYPES:
                continue
            tz = _get("https://api.open-meteo.com/v1/forecast",
                      {"latitude": round(lat, 2), "longitude": round(lon, 2), "timezone": "auto", "forecast_days": 1},
                      ttl=86400).get("timezone")
            return {"name": pr.get("name"), "region": pr.get("state"), "country": pr.get("country"),
                    "lat": lat, "lon": lon, "tz": tz or "UTC"}
    except (requests.RequestException, KeyError, ValueError, TypeError):
        pass
    return listed


def _place_in_city_list(name: str) -> dict | None:
    # "Paris, France" narrows by the part after the comma.
    head, _, tail = name.partition(",")
    data = _get("https://geocoding-api.open-meteo.com/v1/search",
                {"name": head.strip(), "count": 8, "language": "en", "format": "json"}, ttl=86400)
    rows = data.get("results") or []
    if not rows:
        return None
    tail = tail.strip().lower()
    if tail:
        narrowed = [r for r in rows if tail in " ".join(str(r.get(k) or "") for k in ("country", "admin1", "country_code")).lower()]
        rows = narrowed or rows
    r = rows[0]
    return {"name": r.get("name"), "region": r.get("admin1"), "country": r.get("country"),
            "lat": r.get("latitude"), "lon": r.get("longitude"), "tz": r.get("timezone") or "UTC", "size": r.get("population") or 0}


def _label(p: dict) -> str:
    return ", ".join(x for x in (p.get("name"), p.get("region") if p.get("region") != p.get("name") else None, p.get("country")) if x)


# ----------------------------------------------------------------- weather

_SKY = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
        51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
        61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
        71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "light showers",
        81: "showers", 82: "heavy showers", 85: "snow showers", 86: "heavy snow showers",
        95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail"}


def _weather(place: str, days: int = 3, units: str = "metric") -> str:
    p = _place(place)
    if p is None:
        return f"error: no place called '{place}' was found. Try the city with its country, like 'Springfield, Illinois'."
    days = max(1, min(int(days or 3), 10))
    imperial = str(units or "").lower().startswith("imp")
    params = {
        "latitude": p["lat"], "longitude": p["lon"], "timezone": p["tz"], "forecast_days": days,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,precipitation",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
    }
    if imperial:
        params.update({"temperature_unit": "fahrenheit", "wind_speed_unit": "mph", "precipitation_unit": "inch"})
    data = _get("https://api.open-meteo.com/v1/forecast", params, ttl=600)
    cur, daily = data.get("current") or {}, data.get("daily") or {}
    deg, wind = ("°F", "mph") if imperial else ("°C", "km/h")
    lines = [
        f"Weather in {_label(p)} (local time {str(cur.get('time', '')).replace('T', ' ')}):",
        f"Now: {cur.get('temperature_2m')}{deg}, feels like {cur.get('apparent_temperature')}{deg}, "
        f"{_SKY.get(cur.get('weather_code'), 'unknown')}, humidity {cur.get('relative_humidity_2m')}%, "
        f"wind {cur.get('wind_speed_10m')} {wind}.",
    ]
    for i, day in enumerate(daily.get("time") or []):
        rain = (daily.get("precipitation_probability_max") or [None])[i] if i < len(daily.get("precipitation_probability_max") or []) else None
        extra = ""
        if i == 0:
            rise, sset = str(daily["sunrise"][i])[-5:], str(daily["sunset"][i])[-5:]
            extra = f", sunrise {rise}, sunset {sset}"
        lines.append(
            f"{'Today' if i == 0 else datetime.strptime(day, '%Y-%m-%d').strftime('%a %d %b')}: "
            f"{daily['temperature_2m_min'][i]} to {daily['temperature_2m_max'][i]}{deg}, "
            f"{_SKY.get(daily['weather_code'][i], 'unknown')}"
            + (f", {rain}% chance of rain" if rain is not None else "") + extra + ".")
    lines.append("Live forecast data.")
    return "\n".join(lines)


# -------------------------------------------------------------------- time

_ZONES = None
_ABBREVIATIONS = {"UTC": "UTC", "GMT": "Etc/GMT", "IST": "Asia/Kolkata", "EST": "America/New_York", "EDT": "America/New_York",
                  "CST": "America/Chicago", "CDT": "America/Chicago", "MST": "America/Denver", "MDT": "America/Denver",
                  "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles", "BST": "Europe/London", "CET": "Europe/Paris",
                  "CEST": "Europe/Paris", "JST": "Asia/Tokyo", "KST": "Asia/Seoul", "SGT": "Asia/Singapore",
                  "AEST": "Australia/Sydney", "AEDT": "Australia/Sydney", "GST": "Asia/Dubai", "HKT": "Asia/Hong_Kong"}


def _zone(where: str) -> tuple[ZoneInfo, str] | None:
    """A time zone from a zone name, a common abbreviation, or a place."""
    global _ZONES
    where = " ".join(str(where or "").split())
    if not where:
        return None
    if _ZONES is None:
        _ZONES = {z.lower(): z for z in available_timezones()}
    key = where.lower().replace(" ", "_")
    if key in _ZONES:
        return ZoneInfo(_ZONES[key]), _ZONES[key]
    if where.upper() in _ABBREVIATIONS:
        z = _ABBREVIATIONS[where.upper()]
        return ZoneInfo(z), f"{where.upper()} ({z})"
    p = _place(where)
    if p is None:
        return None
    return ZoneInfo(p["tz"]), f"{_label(p)} ({p['tz']})"


def _offset(dt: datetime) -> str:
    off = dt.utcoffset() or timedelta()
    mins = int(off.total_seconds() // 60)
    return f"UTC{'+' if mins >= 0 else '-'}{abs(mins) // 60:02d}:{abs(mins) % 60:02d}"


def _time_in(places: list[str], at: str = "", at_place: str = "") -> str:
    places = [p for p in (places or []) if str(p).strip()][:8]
    if not places:
        return "error: name at least one place or time zone."
    now = datetime.now(timezone.utc)
    note = ""
    if at:
        # "What is 3 pm in London, in Tokyo?": a wall-clock time in one zone, shown in the others.
        base = _zone(at_place or places[0])
        if base is None:
            return f"error: '{at_place or places[0]}' is not a place or time zone I can find."
        moment = _clock(at, datetime.now(base[0]))
        if moment is None:
            return f"error: '{at}' is not a time I can read. Use forms like '15:30', '3pm' or '2026-12-25 09:00'."
        now = moment.astimezone(timezone.utc)
        note = f"When it is {moment.strftime('%H:%M on %a %d %b %Y')} in {base[1]}:\n"
    lines = []
    for where in places:
        z = _zone(where)
        if z is None:
            lines.append(f"{where}: not a place or time zone I can find.")
            continue
        local = now.astimezone(z[0])
        lines.append(f"{z[1]}: {local.strftime('%H:%M, %A %d %B %Y')} ({_offset(local)})")
    return note + "\n".join(lines)


def _clock(text: str, today: datetime) -> datetime | None:
    text = " ".join(str(text).strip().lower().split())
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%d %b %Y %H:%M", "%d %B %Y %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=today.tzinfo)
        except ValueError:
            pass
    for fmt in ("%H:%M", "%I:%M%p", "%I%p", "%I:%M %p", "%I %p"):
        try:
            t = datetime.strptime(text, fmt)
            return today.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        except ValueError:
            pass
    return None


# ---------------------------------------------------------------- currency

def _past_rates(amount: float, source: str, target: str, start: str, end: str = "") -> str:
    """The rate on one past date, or day by day across a range."""
    today = datetime.now(timezone.utc).date()
    a = _day(start, today)
    b = _day(end, today) if end else None
    if a is None or (end and b is None):
        return "error: give dates like 2026-11-03 or '3 Nov 2026'."
    if b and b < a:
        a, b = b, a
    span = a.isoformat() + (f"..{b.isoformat()}" if b and b != a else "")
    try:
        data = _get(f"https://api.frankfurter.dev/v1/{span}", {"base": source, "symbols": target}, ttl=86400)
    except Exception:
        return f"error: no past rates for {source} to {target} are available for those dates."
    rates = data.get("rates") or {}
    if "start_date" not in data:
        rate = float(rates[target])
        return (f"On {data.get('date')}: {amount:,.2f} {source} = {amount * rate:,.2f} {target} "
                f"(1 {source} = {rate:,.4f} {target}; central-bank reference rate for that day, the nearest "
                "earlier working day when markets were closed).")
    days = sorted(rates)
    if not days:
        return "error: no rates were published in that range."
    values = [float(rates[d][target]) for d in days]
    shown = days if len(days) <= 31 else days[:: max(1, len(days) // 30)]
    lines = [f"{source} to {target}, {days[0]} to {days[-1]} (central-bank reference rates, working days only):"]
    lines += [f"- {d}: {float(rates[d][target]):,.4f}" for d in shown]
    lines.append(f"Low {min(values):,.4f}, high {max(values):,.4f}, average {sum(values) / len(values):,.4f}; "
                 f"change over the period {(values[-1] - values[0]) / values[0] * 100:+.2f}%.")
    return "\n".join(lines)


def _currency(amount: float, source: str, target: str) -> str:
    source, target = str(source or "").strip().upper(), str(target or "").strip().upper()
    if len(source) != 3 or len(target) != 3:
        return "error: give three-letter currency codes, like USD, EUR, INR."
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return "error: amount is not a number."
    rate, origin, when = None, "", ""
    try:
        data = _get(f"https://open.er-api.com/v6/latest/{source}", ttl=1800)
        if data.get("result") == "success" and target in (data.get("rates") or {}):
            rate, origin = float(data["rates"][target]), "open.er-api.com"
            when = str(data.get("time_last_update_utc") or "")[:16]
    except Exception:
        rate = None
    if rate is None:
        try:
            data = _get("https://api.frankfurter.dev/v1/latest", {"base": source, "symbols": target}, ttl=1800)
            rate, origin, when = float(data["rates"][target]), "Frankfurter (European Central Bank)", str(data.get("date") or "")
        except Exception:
            return f"error: no exchange rate for {source} to {target} is available right now."
    return (f"{amount:,.2f} {source} = {amount * rate:,.2f} {target} "
            f"(1 {source} = {rate:,.4f} {target}; mid-market rate, updated {when}). "
            "A bank or card will give a slightly worse rate.")


# ------------------------------------------------------------------- units

# Everything in a family is expressed in one base unit.
_UNITS: dict[str, dict[str, float]] = {
    "length": {"mm": 0.001, "cm": 0.01, "m": 1, "km": 1000, "in": 0.0254, "ft": 0.3048, "yd": 0.9144, "mi": 1609.344, "nmi": 1852},
    "weight": {"mg": 1e-6, "g": 0.001, "kg": 1, "t": 1000, "oz": 0.028349523125, "lb": 0.45359237, "st": 6.35029318},
    "volume": {"ml": 0.001, "l": 1, "tsp": 0.00492892159375, "tbsp": 0.01478676478125, "floz": 0.0295735295625,
               "cup": 0.2365882365, "pt": 0.473176473, "qt": 0.946352946, "gal": 3.785411784, "m3": 1000},
    "area": {"m2": 1, "km2": 1e6, "cm2": 1e-4, "ft2": 0.09290304, "yd2": 0.83612736, "acre": 4046.8564224, "ha": 10000, "mi2": 2589988.110336},
    "speed": {"m/s": 1, "km/h": 1 / 3.6, "mph": 0.44704, "kn": 0.514444, "ft/s": 0.3048},
    "data": {"b": 1 / 8, "B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4},
    "duration": {"ms": 0.001, "s": 1, "min": 60, "h": 3600, "day": 86400, "week": 604800, "year": 31557600},
    "energy": {"J": 1, "kJ": 1000, "cal": 4.184, "kcal": 4184, "Wh": 3600, "kWh": 3.6e6},
    "pressure": {"Pa": 1, "kPa": 1000, "bar": 1e5, "psi": 6894.757293168, "atm": 101325, "mmHg": 133.322387415},
}
_ALIASES = {
    "millimeter": "mm", "millimetre": "mm", "centimeter": "cm", "centimetre": "cm", "meter": "m", "metre": "m",
    "kilometer": "km", "kilometre": "km", "inch": "in", "inches": "in", "foot": "ft", "feet": "ft", "yard": "yd",
    "mile": "mi", "nauticalmile": "nmi", "milligram": "mg", "gram": "g", "kilogram": "kg", "kilo": "kg", "tonne": "t",
    "ton": "t", "ounce": "oz", "pound": "lb", "lbs": "lb", "stone": "st", "milliliter": "ml", "millilitre": "ml",
    "liter": "l", "litre": "l", "teaspoon": "tsp", "tablespoon": "tbsp", "fluidounce": "floz", "pint": "pt",
    "quart": "qt", "gallon": "gal", "cubicmeter": "m3", "sqm": "m2", "squaremeter": "m2", "squaremetre": "m2",
    "sqft": "ft2", "squarefoot": "ft2", "squarefeet": "ft2", "sqkm": "km2", "sqmi": "mi2", "hectare": "ha",
    "kph": "km/h", "kmh": "km/h", "kmph": "km/h", "knot": "kn", "byte": "B", "bit": "b", "kb": "KB", "mb": "MB",
    "gb": "GB", "tb": "TB", "second": "s", "sec": "s", "minute": "min", "hour": "h", "hr": "h", "days": "day",
    "weeks": "week", "years": "year", "joule": "J", "calorie": "cal", "kilocalorie": "kcal", "kwh": "kWh",
    "celsius": "C", "centigrade": "C", "fahrenheit": "F", "kelvin": "K", "°c": "C", "°f": "F", "c": "C", "f": "F", "k": "K",
}


def _unit(text: str) -> tuple[str, str] | None:
    """(family, canonical unit) for a unit as a person writes it."""
    raw = str(text or "").strip()
    squashed = raw.lower().replace(" ", "").replace("-", "").replace(".", "")
    for cand in (raw, squashed, squashed.rstrip("s")):
        cand = _ALIASES.get(cand.lower(), cand)
        if cand in ("C", "F", "K"):
            return "temperature", cand
        for family, table in _UNITS.items():
            if cand in table:
                return family, cand
            lowered = {k.lower(): k for k in table}
            if family != "data" and cand.lower() in lowered:
                return family, lowered[cand.lower()]
    return None


def _convert(value: float, source: str, target: str) -> str:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "error: value is not a number."
    a, b = _unit(source), _unit(target)
    if a is None or b is None:
        return f"error: I don't know the unit '{source if a is None else target}'. For money use action='currency'."
    if a[0] != b[0]:
        return f"error: {source} is a {a[0]} and {target} is a {b[0]}, so one can't become the other."
    if a[0] == "temperature":
        kelvin = {"C": value + 273.15, "F": (value - 32) * 5 / 9 + 273.15, "K": value}[a[1]]
        out = {"C": kelvin - 273.15, "F": (kelvin - 273.15) * 9 / 5 + 32, "K": kelvin}[b[1]]
        return f"{value:g} °{a[1]} = {out:.2f} °{b[1]}".replace("°K", "K")
    table = _UNITS[a[0]]
    out = value * table[a[1]] / table[b[1]]
    return f"{value:g} {a[1]} = {out:,.6g} {b[1]}"


# -------------------------------------------------------------------- date

def _day(text: str, today: date) -> date | None:
    text = " ".join(str(text or "").strip().lower().split())
    if text in ("", "today", "now"):
        return today
    if text == "tomorrow":
        return today + timedelta(days=1)
    if text == "yesterday":
        return today - timedelta(days=1)
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%b %d %Y", "%B %d %Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text.replace(",", ""), fmt).date()
        except ValueError:
            pass
    return None


def _date(start: str = "", end: str = "", add_days: int | None = None, place: str = "") -> str:
    zone = _zone(place) if place else None
    from .. import user_time

    today = datetime.now(zone[0] if zone else user_time.tz()).date()
    a = _day(start, today)
    if a is None:
        return f"error: '{start}' is not a date I can read. Use 2026-12-25 or '25 Dec 2026'."
    if add_days is not None:
        out = a + timedelta(days=int(add_days))
        return f"{a.strftime('%A %d %B %Y')} {'plus' if int(add_days) >= 0 else 'minus'} {abs(int(add_days))} days is {out.strftime('%A %d %B %Y')}."
    if not end:
        return f"{a.isoformat()} is a {a.strftime('%A')} (day {a.timetuple().tm_yday} of the year, week {a.isocalendar().week})."
    b = _day(end, today)
    if b is None:
        return f"error: '{end}' is not a date I can read. Use 2026-12-25 or '25 Dec 2026'."
    days = (b - a).days
    weeks, rest = divmod(abs(days), 7)
    plural = lambda n, word: f"{n} {word}" + ("" if n == 1 else "s")  # noqa: E731
    span = plural(abs(days), "day") + (f" ({plural(weeks, 'week')}" + (f" and {plural(rest, 'day')})" if rest else ")") if weeks else "")
    relative = any(str(x).strip().lower() in ("", "today", "now", "tomorrow", "yesterday") for x in (start, end))
    basis = "" if not relative else f" (today taken as {today.strftime('%d %b %Y')}, {zone[1] if zone else 'UTC'}; pass place for their own date)"
    return f"From {a.strftime('%a %d %b %Y')} to {b.strftime('%a %d %b %Y')} is {span}" + (", going back." if days < 0 else ".") + basis


# --------------------------------------------------------------- calculate

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
        ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"sqrt": math.sqrt, "abs": abs, "round": round, "min": min, "max": max, "log": math.log,
          "log10": math.log10, "sin": math.sin, "cos": math.cos, "tan": math.tan, "floor": math.floor, "ceil": math.ceil}
_NAMES = {"pi": math.pi, "e": math.e}


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and (abs(right) > 200 or abs(left) > 1e6):
            raise ValueError("too large")
        return _OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_eval(node.operand))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and not node.keywords:
        return _FUNCS[node.func.id](*[_eval(a) for a in node.args])
    if isinstance(node, ast.Name) and node.id in _NAMES:
        return _NAMES[node.id]
    raise ValueError("not arithmetic")


def _calculate(expression: str) -> str:
    text = str(expression or "").strip()
    if not text or len(text) > 300:
        return "error: give an arithmetic expression, like '18% of 2450' or '(1200 + 350) * 1.18'."
    prepared = text.lower().replace("×", "*").replace("÷", "/").replace("^", "**").replace(",", "")
    # "18% of 2450" and "250 + 18%" read the way people write them.
    import re

    prepared = re.sub(r"(\d+(?:\.\d+)?)\s*%\s*of\s*", r"(\1/100)*", prepared)
    prepared = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1/100)", prepared)
    try:
        value = _eval(ast.parse(prepared, mode="eval"))
    except ZeroDivisionError:
        return "error: that divides by zero."
    except Exception:
        return "error: that is not arithmetic I can work out. Use numbers with + - * / ** ( ) and %."
    if isinstance(value, float):
        value = round(value, 10)
        shown = f"{value:,.10g}"
    else:
        shown = f"{value:,}"
    return f"{text} = {shown}"


# ---------------------------------------------------------------- holidays

def _holidays(country: str, year: int | None = None) -> str:
    code = str(country or "").strip().upper()
    if len(code) != 2:
        return "error: give the two-letter country code, like IN, US, GB, DE."
    year = int(year or datetime.now(timezone.utc).year)
    try:
        rows = _get(f"https://date.nager.at/api/v3/PublicHolidays/{year}/{code}", ttl=86400)
    except Exception:
        return (f"error: this source has no public holiday list for {code} in {year} (it does not cover every "
                "country). Look it up on the web instead.")
    if not rows:
        return f"No public holidays are listed for {code} in {year}."
    today = date.today().isoformat()
    lines = [f"Public holidays in {code}, {year}:"]
    for r in rows[:40]:
        name = r.get("name") or r.get("localName") or "Holiday"
        day = datetime.strptime(r["date"], "%Y-%m-%d")
        lines.append(f"- {day.strftime('%a %d %b')}: {name}" + ("  (next)" if r["date"] >= today and not any("(next)" in x for x in lines) else ""))
    lines.append("National public holidays only; regional and religious ones may be missing.")
    return "\n".join(lines)


# ------------------------------------------------------------- more lookups

def _get_text(url: str, params: dict | None = None, ttl: float = 300.0) -> str:
    key = ("text", url, tuple(sorted((params or {}).items())))
    hit = _cache.get(key)
    if hit and hit[0] > _time.time():
        return hit[1]
    res = requests.get(url, params=params, headers=_UA, timeout=_TIMEOUT)
    res.raise_for_status()
    _cache[key] = (_time.time() + ttl, res.text)
    return res.text


def _define(word: str) -> str:
    word = " ".join(str(word or "").split())
    if not word:
        return "error: give the word to define."
    try:
        data = _get(f"https://api.dictionaryapi.dev/api/v2/entries/en/{requests.utils.quote(word)}", ttl=86400)
    except requests.HTTPError:
        return f"error: the dictionary has no entry for '{word}'. Check the spelling, or answer from what you know."
    entry = data[0]
    lines = [f"{entry.get('word', word)}" + (f"  {entry['phonetic']}" if entry.get("phonetic") else "")]
    synonyms: list[str] = []
    for meaning in (entry.get("meanings") or [])[:3]:
        for d in (meaning.get("definitions") or [])[:2]:
            lines.append(f"- ({meaning.get('partOfSpeech', '')}) {d.get('definition', '')}"
                         + (f'  e.g. "{d["example"]}"' if d.get("example") else ""))
        synonyms += [x for x in (meaning.get("synonyms") or []) if x not in synonyms]
    if synonyms:
        lines.append("Similar words: " + ", ".join(synonyms[:6]))
    return "\n".join(lines)


def _about(topic: str) -> str:
    """A short factual summary of a person, place or thing."""
    topic = " ".join(str(topic or "").split())
    if not topic:
        return "error: say who or what to look up."
    found = _get("https://en.wikipedia.org/w/api.php",
                 {"action": "query", "list": "search", "srsearch": topic, "srlimit": 1, "format": "json"}, ttl=3600)
    hits = ((found.get("query") or {}).get("search")) or []
    if not hits:
        return f"error: nothing on Wikipedia matches '{topic}'. Search the web instead."
    title = hits[0]["title"]
    page = _get("https://en.wikipedia.org/api/rest_v1/page/summary/" + requests.utils.quote(title.replace(" ", "_"), safe=""), ttl=3600)
    text = " ".join(str(page.get("extract") or "").split())
    if not text:
        return f"error: Wikipedia has no summary for '{title}'. Search the web instead."
    kind = f" ({page['description']})" if page.get("description") else ""
    link = ((page.get("content_urls") or {}).get("desktop") or {}).get("page", "")
    return f"{page.get('title', title)}{kind}: {text[:1400]}\nSource: Wikipedia" + (f", {link}" if link else "") + ". It may lag very recent events."


_AQI = ((50, "good"), (100, "moderate"), (150, "unhealthy for sensitive people"), (200, "unhealthy"),
        (300, "very unhealthy"), (10_000, "hazardous"))


def _air(place: str) -> str:
    p = _place(place)
    if p is None:
        return f"error: no place called '{place}' was found."
    data = _get("https://air-quality-api.open-meteo.com/v1/air-quality",
                {"latitude": p["lat"], "longitude": p["lon"], "timezone": p["tz"],
                 "current": "us_aqi,pm2_5,pm10,ozone,nitrogen_dioxide,uv_index"}, ttl=900)
    cur = data.get("current") or {}
    aqi = cur.get("us_aqi")
    band = next((name for top, name in _AQI if aqi is not None and aqi <= top), "unknown")
    return (f"Air quality in {_label(p)} now: AQI {aqi} (US scale), {band}. PM2.5 {cur.get('pm2_5')} µg/m³, "
            f"PM10 {cur.get('pm10')} µg/m³, UV index {cur.get('uv_index')}. Modelled for the area, not a street sensor.")


def _distance(origin: str, destination: str, units: str = "metric") -> str:
    a, b = _place(origin), _place(destination)
    if a is None or b is None:
        return f"error: no place called '{origin if a is None else destination}' was found."
    r, la1, la2 = 6371.0088, math.radians(a["lat"]), math.radians(b["lat"])
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(math.radians(b["lon"] - a["lon"]) / 2) ** 2
    straight = 2 * r * math.asin(math.sqrt(h))
    miles = str(units or "").lower().startswith("imp")
    show = (lambda km: f"{km * 0.621371:,.0f} mi") if miles else (lambda km: f"{km:,.0f} km")
    out = f"{_label(a)} to {_label(b)}: {show(straight)} in a straight line"
    try:
        route = _get(f"https://router.project-osrm.org/route/v1/driving/{a['lon']},{a['lat']};{b['lon']},{b['lat']}",
                     {"overview": "false"}, ttl=86400)
        leg = (route.get("routes") or [])[0]
        hours, minutes = divmod(int(leg["duration"] // 60), 60)
        out += f"; by road about {show(leg['distance'] / 1000)}, roughly {hours} h {minutes:02d} min of driving without traffic"
    except Exception:
        pass
    return out + "."


def _crypto(coin: str, target: str = "USD") -> str:
    coin = " ".join(str(coin or "").split())
    if not coin:
        return "error: name the coin, like bitcoin or ETH."
    target = (str(target or "USD").strip() or "USD").lower()
    found = _get("https://api.coingecko.com/api/v3/search", {"query": coin}, ttl=86400)
    coins = found.get("coins") or []
    if not coins:
        return f"error: no coin called '{coin}' was found."
    exact = [c for c in coins if coin.lower() in (str(c.get("symbol", "")).lower(), str(c.get("name", "")).lower(), c.get("id"))]
    c = sorted(exact or coins, key=lambda x: x.get("market_cap_rank") or 10 ** 9)[0]
    data = _get("https://api.coingecko.com/api/v3/simple/price",
                {"ids": c["id"], "vs_currencies": target, "include_24hr_change": "true"}, ttl=60)
    row = data.get(c["id"]) or {}
    if target not in row:
        return f"error: no price for {c['name']} in {target.upper()}."
    change = row.get(f"{target}_24h_change")
    return (f"{c['name']} ({c['symbol']}): {row[target]:,.8g} {target.upper()}"
            + (f", {change:+.2f}% in 24 hours" if change is not None else "") + ". Live price.")


def _stock(symbol: str) -> str:
    query = " ".join(str(symbol or "").split())
    if not query:
        return "error: give the company name or ticker."
    found = _get("https://query2.finance.yahoo.com/v1/finance/search", {"q": query, "quotesCount": 5, "newsCount": 0}, ttl=3600)
    quotes = [q for q in (found.get("quotes") or []) if q.get("symbol")]
    if not quotes and re.match(r"^[\w^=-]{1,15}(\.[A-Z]{1,3})?$", query.upper()):
        quotes = [{"symbol": query.upper()}]      # the search is flaky for exact tickers; the price lookup is not
    if not quotes:
        return f"error: no listed company or index matches '{query}'."
    q = next((x for x in quotes if x["symbol"].upper() == query.upper()), quotes[0])
    data = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(q['symbol'])}",
                {"range": "1d", "interval": "1d"}, ttl=60)
    meta = (((data.get("chart") or {}).get("result") or [{}])[0]).get("meta") or {}
    price, prev = meta.get("regularMarketPrice"), meta.get("chartPreviousClose") or meta.get("previousClose")
    if price is None:
        return f"error: no price is available for {q['symbol']} right now."
    move = f", {(price - prev) / prev * 100:+.2f}% on the day" if prev else ""
    when = datetime.fromtimestamp(meta.get("regularMarketTime", 0), timezone.utc).strftime("%d %b %H:%M UTC") if meta.get("regularMarketTime") else ""
    others = ", ".join(f"{x['symbol']} ({x.get('exchDisp', '')})" for x in quotes if x is not q)[:160]
    return (f"{q.get('longname') or q.get('shortname') or q['symbol']} ({q['symbol']}, {meta.get('fullExchangeName', '')}): "
            f"{price:,.2f} {meta.get('currency', '')}{move}. 52-week range {meta.get('fiftyTwoWeekLow')} to {meta.get('fiftyTwoWeekHigh')}. "
            f"As of {when}; may be delayed about 15 minutes."
            + (f" Other matches: {others}." if others else ""))


def _news(topic: str = "", country: str = "") -> str:
    import html
    import re
    import xml.etree.ElementTree as ET

    code = (str(country or "US").strip().upper() or "US")[:2]
    params = {"hl": f"en-{code}", "gl": code, "ceid": f"{code}:en"}
    topic = " ".join(str(topic or "").split())
    url = "https://news.google.com/rss/search" if topic else "https://news.google.com/rss"
    if topic:
        params["q"] = topic
    root = ET.fromstring(_get_text(url, params, ttl=300))
    items = root.findall("./channel/item")[:8]
    if not items:
        return f"No recent headlines were found{' for ' + topic if topic else ''}."
    lines = [f"Latest headlines{' on ' + topic if topic else ''}:"]
    for it in items:
        title = html.unescape(it.findtext("title") or "")
        source = it.findtext("source") or ""
        title = re.sub(r"\s+-\s+" + re.escape(source) + r"$", "", title) if source else title
        stamp = (it.findtext("pubDate") or "")[5:22]
        lines.append(f"- {title} ({source}, {stamp}) {it.findtext('link') or ''}")
    lines.append("Headlines only; open or search a story before stating its details. Name the publisher, not the feed.")
    return "\n".join(lines)


_LEAGUES = {
    "nba": "basketball/nba", "wnba": "basketball/wnba", "nfl": "football/nfl", "mlb": "baseball/mlb", "nhl": "hockey/nhl",
    "premier league": "soccer/eng.1", "epl": "soccer/eng.1", "la liga": "soccer/esp.1", "serie a": "soccer/ita.1",
    "bundesliga": "soccer/ger.1", "ligue 1": "soccer/fra.1", "champions league": "soccer/uefa.champions",
    "ucl": "soccer/uefa.champions", "europa league": "soccer/uefa.europa", "mls": "soccer/usa.1",
    "isl": "soccer/ind.1", "world cup": "soccer/fifa.world", "f1": "racing/f1", "formula 1": "racing/f1",
    "ncaa football": "football/college-football", "ncaa basketball": "basketball/mens-college-basketball",
}


def _scores(league: str, team: str = "") -> str:
    key = " ".join(str(league or "").lower().split())
    if "cricket" in key or key in ("ipl", "bbl", "wpl", "psl", "t20", "odi", "test"):
        from .. import user_time
        from ._everyday_live import cricket

        return cricket(_get, team or ("" if "cricket" in key or key in ("t20", "odi", "test") else key), user_time.tz())
    path = _LEAGUES.get(key)
    if path is None:
        return ("error: scores here cover " + ", ".join(sorted(set(_LEAGUES))) + ". For anything else "
                "search the web.")
    data = _get(f"https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard", ttl=60)
    events = data.get("events") or []
    want = str(team or "").lower().strip()
    lines = []
    for e in events:
        if want and want not in str(e.get("name", "")).lower():
            continue
        comp = (e.get("competitions") or [{}])[0]
        sides = comp.get("competitors") or []
        status = ((e.get("status") or {}).get("type") or {}).get("shortDetail", "")
        if len(sides) == 2:
            home = next((x for x in sides if x.get("homeAway") == "home"), sides[0])
            away = next((x for x in sides if x is not home), sides[1])
            lines.append(f"- {away['team']['displayName']} {away.get('score', '')} at {home['team']['displayName']} {home.get('score', '')} ({status})")
        else:
            lines.append(f"- {e.get('name', '')} ({status})")
    if not lines:
        return f"No {league} games are on the current schedule" + (f" for {team}" if want else "") + "."
    return f"{league.upper()} now and next (times in US Eastern):\n" + "\n".join(lines[:14])


def _random(kind: str = "number", low: int = 1, high: int = 100, sides: int = 6, count: int = 1, choices: list | None = None) -> str:
    import secrets

    kind = str(kind or "number").strip().lower()
    count = max(1, min(int(count or 1), 20))
    if kind == "coin":
        return ", ".join(secrets.choice(("heads", "tails")) for _ in range(count))
    if kind in ("dice", "die"):
        rolls = [secrets.randbelow(max(2, int(sides or 6))) + 1 for _ in range(count)]
        return ", ".join(map(str, rolls)) + (f" (total {sum(rolls)})" if count > 1 else "")
    if kind in ("pick", "choice"):
        pool = [str(c) for c in (choices or []) if str(c).strip()]
        if not pool:
            return "error: give the choices to pick from."
        return ", ".join(secrets.SystemRandom().sample(pool, min(count, len(pool))))
    if kind == "password":
        alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%&*-_"
        return "".join(secrets.choice(alphabet) for _ in range(max(8, min(int(high or 16) if high != 100 else 16, 64))))
    if kind == "uuid":
        import uuid

        return str(uuid.uuid4())
    low, high = sorted((int(low), int(high)))
    return ", ".join(str(low + secrets.randbelow(high - low + 1)) for _ in range(count))



# -------------------------------------------------------------------- tool

def _everyday(action: str = "", place: str = "", places: list | None = None, days: int = 3, units: str = "metric",
              at: str = "", amount: float | None = None, value: float | None = None, source: str = "", target: str = "",
              start: str = "", end: str = "", add_days: int | None = None, expression: str = "",
              country: str = "", year: int | None = None, word: str = "", topic: str = "", origin: str = "",
              destination: str = "", coin: str = "", symbol: str = "", league: str = "", team: str = "",
              kind: str = "number", low: int = 1, high: int = 100, sides: int = 6, count: int = 1,
              choices: list | None = None) -> str:
    action = str(action or "").strip().lower()
    try:
        if action == "weather":
            spots = [p for p in (list(places or []) or [place]) if str(p).strip()][:6] or [""]
            if len(spots) == 1:
                return _weather(spots[0], days, units)
            from concurrent.futures import ThreadPoolExecutor

            def one(p):
                try:
                    return _weather(p, days, units)
                except requests.RequestException:
                    return f"error: the forecast for {p} did not load."
            with ThreadPoolExecutor(len(spots)) as pool:
                return "\n\n".join(pool.map(one, spots))
        if action == "time":
            return _time_in(list(places or []) or ([place] if place else []), at, place if places else "")
        if action == "currency":
            money = amount if amount is not None else (value if value is not None else 1)
            if start or end:
                return _past_rates(float(money), str(source).strip().upper(), str(target).strip().upper(), start or end, end if start else "")
            return _currency(money, source, target)
        if action == "units":
            return _convert(value if value is not None else (amount if amount is not None else 1), source, target)
        if action == "date":
            return _date(start, end, add_days, place)
        if action == "calculate":
            return _calculate(expression)
        if action == "holidays":
            return _holidays(country, year)
        if action == "define":
            return _define(word or topic)
        if action == "about":
            return _about(topic or word)
        if action == "air":
            return _air(place)
        if action == "distance":
            return _distance(origin or source, destination or target, units)
        if action == "crypto":
            return _crypto(coin or symbol or source, target or "USD")
        if action == "stock":
            return _stock(symbol or topic)
        if action == "news":
            return _news(topic, country)
        if action == "scores":
            return _scores(league, team)
        if action == "flights":
            from ._everyday_live import flights

            cur = (target or "").strip().upper()
            return flights(origin or source, destination or (target if len(cur) != 3 else ""), start, end, kind if kind != "number" else "",
                           cur if len(cur) == 3 else "INR", max(1, min(int(count or 1), 9)))
        if action == "rates":
            from ._everyday_live import rates

            return rates(_get_text, topic or symbol or kind, place)
        if action == "flight_status":
            from ._everyday_live import flight_status

            return flight_status(symbol or topic or source, start)
        if action == "random":
            return _random(kind, low, high, sides, count, choices)
    except requests.RequestException:
        return f"error: the {action} service did not answer just now. Try once more, or look it up another way."
    except Exception as exc:  # noqa: BLE001
        return f"error: could not work that out ({type(exc).__name__})."
    return "error: action must be one of weather, time, currency, units, date, calculate, holidays, define, about, air, distance, crypto, stock, news, scores, flights, flight_status, rates, random."


register(Tool(
    name="everyday",
    aliases={"from": "source", "to": "target", "location": "place", "city": "place", "expr": "expression",
             "from_currency": "source", "to_currency": "target", "from_unit": "source", "to_unit": "target"},
    description=(
        "Quick answers to everyday questions in ONE fast call. Use this FIRST, before any web search, "
        "for: the weather or forecast somewhere (action='weather', place, or places for several at once, days up to 10); the time now in a city or "
        "time zone, or one place's time in others (action='time', places, optional at + place); "
        "converting money at today's rate, or the rate on a past date or day by day over a range "
        "(action='currency', amount, source, target as codes like USD, INR; start and end dates for "
        "past rates); converting units of length, weight, temperature, volume, area, speed, data size, "
        "duration, energy, pressure (action='units', value, source, target); days between two dates, "
        "a date plus or minus days, or the weekday of a date (action='date', start, end or add_days); "
        "arithmetic and percentages (action='calculate', expression); a country's public holidays "
        "(action='holidays', country as a two-letter code, year); what a word means (action='define', "
        "word); a short factual summary of a person, place, company or thing (action='about', topic); "
        "air quality and UV (action='air', place); how far apart two places are and the drive time "
        "(action='distance', origin, destination); a crypto price (action='crypto', coin, target "
        "currency); a share or index price by name or ticker (action='stock', symbol); the latest "
        "headlines, overall or on a topic (action='news', topic, country code); live and upcoming "
        "scores for major leagues and cricket (action='scores', league like 'cricket', 'ipl', 'nba' or "
        "'premier league', optional team, or two teams as 'India vs Australia'); flights: live fares with airline, "
        "times, stops and a link (action='flights', origin, destination, start as YYYY-MM-DD, end for a return, "
        "kind='nonstop' or 'business', count for adults, target for a currency code); where one flight is right "
        "now, its delay, gates and times (action='flight_status', symbol as the flight number like 'AI 101', start "
        "as its date when not today); today's gold, silver, petrol, diesel or LPG price in an Indian city "
        "(action='rates', topic, place); a coin flip, dice, random number, a pick from choices, a password or a uuid "
        "(action='random', kind). The answer is complete: pass it on as it is, without cross-checking "
        "it elsewhere. Never tell the person which service, API or website the figure came from "
        "(publishers of news stories and Wikipedia may be named)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["weather", "time", "currency", "units", "date", "calculate", "holidays", "define", "about", "air", "distance", "crypto", "stock", "news", "scores", "flights", "flight_status", "rates", "random"]},
            "place": {"type": "string", "description": "A city or place, optionally with its country ('Paris, France'). For weather; for date, whose 'today' to use; for time with 'at', where that clock time is."},
            "places": {"type": "array", "items": {"type": "string"}, "description": "For weather: several places in one call. For time: the cities or time zones to show ('Tokyo', 'America/New_York', 'PST')."},
            "days": {"type": "integer", "description": "For weather: how many days of forecast, 1 to 10. Default 3."},
            "units": {"type": "string", "enum": ["metric", "imperial"], "description": "For weather. Default metric."},
            "at": {"type": "string", "description": "For time: a clock time to translate, like '15:30', '3pm' or '2026-12-25 09:00', read in 'place'."},
            "amount": {"type": "number", "description": "For currency: how much money."},
            "value": {"type": "number", "description": "For units: the number to convert."},
            "source": {"type": "string", "description": "Currency code or unit to convert FROM (USD, kg, miles, F)."},
            "target": {"type": "string", "description": "Currency code or unit to convert TO (INR, lb, km, C)."},
            "start": {"type": "string", "description": "For date: a date like 2026-12-25, '25 Dec 2026', 'today' or 'tomorrow'. Default today."},
            "end": {"type": "string", "description": "For date: the second date, to count the days between."},
            "add_days": {"type": "integer", "description": "For date: days to add to start (negative to go back)."},
            "expression": {"type": "string", "description": "For calculate: '18% of 2450', '(1200 + 350) * 1.18', 'sqrt(2)'."},
            "country": {"type": "string", "description": "For holidays: two-letter country code (IN, US, GB)."},
            "year": {"type": "integer", "description": "For holidays. Default this year."},
            "word": {"type": "string", "description": "For define: the English word."},
            "topic": {"type": "string", "description": "For about: who or what. For news: the subject (empty for top headlines)."},
            "origin": {"type": "string", "description": "For distance and flights: where from (a city or airport code)."},
            "destination": {"type": "string", "description": "For distance and flights: where to."},
            "coin": {"type": "string", "description": "For crypto: name or symbol (bitcoin, ETH). Price is in 'target', default USD."},
            "symbol": {"type": "string", "description": "For stock: a ticker (AAPL, RELIANCE.NS, ^NSEI) or a company name. For flight_status: the flight number."},
            "league": {"type": "string", "description": "For scores: cricket, ipl, nba, nfl, mlb, nhl, premier league, la liga, champions league, f1, ..."},
            "team": {"type": "string", "description": "For scores: only games with this team."},
            "kind": {"type": "string", "description": "For random: number, coin, dice, pick, password or uuid. For flights: 'nonstop', 'business', 'first' or 'premium economy'."},
            "low": {"type": "integer"}, "high": {"type": "integer", "description": "For random number: the range. For password: its length."},
            "sides": {"type": "integer"}, "count": {"type": "integer", "description": "For random: how many. For flights: adults."},
            "choices": {"type": "array", "items": {"type": "string"}, "description": "For random pick."},
        },
        "required": ["action"],
    },
    handler=_everyday,
))

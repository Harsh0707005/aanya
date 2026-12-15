"""everyday: quick facts in one call. The network is faked throughout."""
import pytest

from orchestrator.tools import everyday as ev
from orchestrator.tools.registry import all_schemas

PLACE = {"results": [{"name": "Pune", "admin1": "Maharashtra", "country": "India", "latitude": 18.5, "longitude": 73.8, "timezone": "Asia/Kolkata"},
                     {"name": "Pune", "admin1": "Elsewhere", "country": "Nowhere", "latitude": 1, "longitude": 1, "timezone": "UTC"}]}
FORECAST = {"current": {"time": "2026-12-15T09:00", "temperature_2m": 24.1, "apparent_temperature": 25.0, "relative_humidity_2m": 55,
                        "weather_code": 2, "wind_speed_10m": 9.0},
            "daily": {"time": ["2026-12-15", "2026-12-16"], "weather_code": [2, 61], "temperature_2m_max": [30.1, 28.0],
                      "temperature_2m_min": [16.0, 17.2], "precipitation_probability_max": [5, 70],
                      "sunrise": ["2026-12-15T06:58", "2026-12-16T06:59"], "sunset": ["2026-12-15T18:01", "2026-12-16T18:01"]}}


@pytest.fixture
def net(monkeypatch):
    calls = []

    def fake(url, params=None, ttl=600.0):
        calls.append((url, params))
        if "photon" in url:
            return {}
        if "geocoding" in url:
            return PLACE if (params or {}).get("name", "").lower() != "atlantis" else {}
        if "forecast" in url:
            return FORECAST
        if "open.er-api.com" in url:
            return {"result": "success", "rates": {"INR": 92.5, "EUR": 0.93}, "time_last_update_utc": "Mon, 14 Dec 2026 00:02:31 +0000"}
        if "nager" in url:
            return [{"date": "2026-01-01", "name": "New Year's Day"}, {"date": "2026-12-25", "name": "Christmas Day"}]
        if "photon" in url:
            return {}
        raise AssertionError(url)

    monkeypatch.setattr(ev, "_get", fake)
    return calls


def test_weather_gives_now_and_the_days_with_its_source(net):
    out = ev._everyday(action="weather", place="Pune", days=2)
    assert "Pune, Maharashtra, India" in out and "24.1°C" in out and "partly cloudy" in out
    assert "70% chance of rain" in out and "sunrise 06:58" in out and "Open-Meteo" not in out
    assert ev._everyday(action="weather", place="Atlantis").startswith("error:")
    assert "°F" in ev._everyday(action="weather", place="Pune", units="imperial")


def test_a_country_after_the_comma_picks_that_match(net):
    assert ev._place("Pune, Nowhere")["country"] == "Nowhere"
    assert ev._place("Pune")["country"] == "India"


def test_time_takes_zones_abbreviations_and_places(net):
    out = ev._everyday(action="time", places=["Asia/Tokyo", "PST", "Pune"])
    assert "Asia/Tokyo" in out and "UTC+09:00" in out and "America/Los_Angeles" in out and "Asia/Kolkata" in out
    moved = ev._everyday(action="time", places=["Asia/Tokyo"], at="15:00", place="Europe/London")
    assert "When it is 15:00" in moved and ("00:00" in moved or "23:00" in moved)
    assert ev._everyday(action="time").startswith("error:")


def test_currency_converts_and_says_where_the_rate_is_from(net):
    out = ev._everyday(action="currency", amount=100, source="usd", target="inr")
    assert "100.00 USD = 9,250.00 INR" in out and "er-api" not in out
    assert ev._everyday(action="currency", amount=1, source="dollars", target="inr").startswith("error:")


def test_currency_falls_back_to_the_second_source(monkeypatch):
    def fake(url, params=None, ttl=600.0):
        if "open.er-api.com" in url:
            raise RuntimeError("down")
        return {"rates": {"INR": 92.0}, "date": "2026-12-14"}

    monkeypatch.setattr(ev, "_get", fake)
    out = ev._everyday(action="currency", amount=2, source="USD", target="INR")
    assert "184.00 INR" in out and "Frankfurter" not in out


@pytest.mark.parametrize("value,source,target,expect", [
    (5, "miles", "km", "8.04672 km"), (72, "F", "celsius", "22.22 °C"), (0, "C", "K", "273.15 K"),
    (10, "kg", "lbs", "22.0462 lb"), (1, "GB", "MB", "1,000 MB"), (1, "GiB", "MiB", "1,024 MiB"),
    (90, "minutes", "hours", "1.5 h"), (100, "km/h", "mph", "62.1371 mph"),
])
def test_units(value, source, target, expect):
    assert expect in ev._everyday(action="units", value=value, source=source, target=target)


def test_units_refuses_a_mismatch_and_an_unknown_unit():
    assert "can't become" in ev._everyday(action="units", value=3, source="kg", target="km")
    assert ev._everyday(action="units", value=3, source="smoots", target="km").startswith("error:")


def test_dates():
    assert "11 days (1 week and 4 days)" in ev._everyday(action="date", start="2026-12-14", end="25 Dec 2026")
    assert "Friday 29 January 2027" in ev._everyday(action="date", start="2026-12-15", add_days=45)
    assert "is a Sunday" in ev._everyday(action="date", start="14 Feb 2027")
    assert "going back" in ev._everyday(action="date", start="2026-12-25", end="2026-12-20")
    assert "today taken as" in ev._everyday(action="date", start="today", end="2027-01-01")
    assert ev._everyday(action="date", start="someday").startswith("error:")


@pytest.mark.parametrize("expression,expect", [("18% of 2450", "= 441"), ("(1200 + 350) * 1.18", "= 1,829"), ("2^10", "= 1,024"), ("7 × 6", "= 42")])
def test_calculate(expression, expect):
    assert ev._everyday(action="calculate", expression=expression).endswith(expect)


@pytest.mark.parametrize("bad", ["__import__('os').system('id')", "open('/etc/passwd')", "9**9**9", "1/0", "x + 1", ""])
def test_calculate_only_does_arithmetic(bad):
    assert ev._everyday(action="calculate", expression=bad).startswith("error:")


def test_holidays(net):
    out = ev._everyday(action="holidays", country="us", year=2026)
    assert "Christmas Day" in out and "Nager" not in out
    assert ev._everyday(action="holidays", country="India").startswith("error:")


def test_a_service_that_is_down_is_an_error_not_a_crash(monkeypatch):
    import requests

    def down(*a, **k):
        raise requests.ConnectionError("no")

    monkeypatch.setattr(ev, "_get", down)
    assert ev._everyday(action="weather", place="Pune").startswith("error:")
    assert ev._everyday(action="nonsense").startswith("error:")


def test_it_is_registered_for_everyone_and_always_fully_described():
    from orchestrator import core
    from orchestrator.tools import policy

    schema = next(s for s in all_schemas() if s["name"] == "everyday")
    assert schema["parameters"]["required"] == ["action"]
    from types import SimpleNamespace

    assert "everyday" in core._CORE_TOOLS and policy.classify(SimpleNamespace(name="everyday")) == policy.PLATFORM


def test_define_about_air_and_distance(monkeypatch):
    def fake(url, params=None, ttl=600.0):
        if "dictionaryapi" in url:
            return [{"word": "ephemeral", "phonetic": "/e/", "meanings": [{"partOfSpeech": "adjective", "synonyms": ["fleeting"],
                     "definitions": [{"definition": "Lasting a short time.", "example": "an ephemeral joy"}]}]}]
        if "w/api.php" in url:
            return {"query": {"search": [{"title": "Mount Everest"}]}}
        if "page/summary" in url:
            return {"title": "Mount Everest", "description": "Earth's highest mountain", "extract": "Mount Everest is 8,849 m high.",
                    "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Mount_Everest"}}}
        if "geocoding" in url:
            far = (params or {}).get("name") == "Mumbai"
            return {"results": [{"name": (params or {}).get("name"), "country": "India", "latitude": 19.07 if far else 18.52,
                                 "longitude": 72.87 if far else 73.85, "timezone": "Asia/Kolkata"}]}
        if "air-quality" in url:
            return {"current": {"us_aqi": 126, "pm2_5": 45.8, "pm10": 52.4, "uv_index": 3}}
        if "osrm" in url:
            return {"routes": [{"distance": 148000, "duration": 9900}]}
        if "photon" in url:
            return {}
        raise AssertionError(url)

    monkeypatch.setattr(ev, "_get", fake)
    assert "Lasting a short time." in ev._everyday(action="define", word="ephemeral") and "fleeting" in ev._everyday(action="define", word="ephemeral")
    about = ev._everyday(action="about", topic="how tall is everest")
    assert "8,849 m" in about and "Wikipedia" in about
    assert "AQI 126" in ev._everyday(action="air", place="Pune") and "unhealthy for sensitive people" in ev._everyday(action="air", place="Pune")
    d = ev._everyday(action="distance", origin="Pune", destination="Mumbai")
    assert "straight line" in d and "by road about 148 km" in d and "2 h 45 min" in d


def test_crypto_and_stock(monkeypatch):
    def fake(url, params=None, ttl=600.0):
        if "coingecko.com/api/v3/search" in url:
            return {"coins": [{"id": "ethereum-classic", "name": "Ethereum Classic", "symbol": "ETC", "market_cap_rank": 30},
                              {"id": "ethereum", "name": "Ethereum", "symbol": "ETH", "market_cap_rank": 2}]}
        if "simple/price" in url:
            return {"ethereum": {"inr": 130834, "inr_24h_change": -3.57}}
        if "finance/search" in url:
            return {"quotes": [{"symbol": "RELIANCE.NS", "longname": "Reliance Industries Limited", "exchDisp": "NSE"}]}
        if "finance/chart" in url:
            return {"chart": {"result": [{"meta": {"regularMarketPrice": 1283.7, "chartPreviousClose": 1284.7, "currency": "INR",
                    "fullExchangeName": "NSE", "regularMarketTime": 1797242938, "fiftyTwoWeekLow": 1100, "fiftyTwoWeekHigh": 1611.8}}]}}
        if "photon" in url:
            return {}
        raise AssertionError(url)

    monkeypatch.setattr(ev, "_get", fake)
    c = ev._everyday(action="crypto", coin="eth", target="INR")
    assert "Ethereum (ETH): 130,834 INR" in c and "-3.57%" in c
    s = ev._everyday(action="stock", symbol="reliance")
    assert "Reliance Industries Limited (RELIANCE.NS" in s and "1,283.70 INR" in s and "-0.08%" in s


def test_news_and_scores(monkeypatch):
    rss = ("<rss><channel><item><title>Budget passes - The Daily Example</title><link>https://example.test/a</link>"
           "<pubDate>Mon, 14 Dec 2026 10:00:00 GMT</pubDate><source>The Daily Example</source></item></channel></rss>")
    monkeypatch.setattr(ev, "_get_text", lambda url, params=None, ttl=300.0: rss)
    n = ev._everyday(action="news", topic="budget", country="IN")
    assert "- Budget passes (The Daily Example" in n and "https://example.test/a" in n
    board = {"events": [{"name": "Toronto Raptors at Charlotte Hornets", "status": {"type": {"shortDetail": "Final"}},
             "competitions": [{"competitors": [{"homeAway": "home", "score": "101", "team": {"displayName": "Charlotte Hornets"}},
                                               {"homeAway": "away", "score": "99", "team": {"displayName": "Toronto Raptors"}}]}]}]}
    monkeypatch.setattr(ev, "_get", lambda url, params=None, ttl=600.0: board)
    assert "Toronto Raptors 99 at Charlotte Hornets 101 (Final)" in ev._everyday(action="scores", league="NBA")
    assert "No nba games" in ev._everyday(action="scores", league="nba", team="lakers")
    assert ev._everyday(action="scores", league="kabaddi").startswith("error:")


def test_random():
    assert ev._everyday(action="random", kind="coin") in ("heads", "tails")
    assert 1 <= int(ev._everyday(action="random", kind="dice")) <= 6
    assert 5 <= int(ev._everyday(action="random", low=5, high=7)) <= 7
    assert ev._everyday(action="random", kind="pick", choices=["a", "b"]) in ("a", "b")
    assert len(ev._everyday(action="random", kind="password")) == 16
    assert ev._everyday(action="random", kind="pick").startswith("error:")


def test_past_rates_for_a_day_and_a_range(monkeypatch):
    def fake(url, params=None, ttl=600.0):
        if ".." in url:
            return {"start_date": "2026-12-01", "rates": {"2026-12-01": {"INR": 92.5}, "2026-12-02": {"INR": 93.0}}}
        return {"date": "2026-11-03", "rates": {"INR": 94.75}}

    monkeypatch.setattr(ev, "_get", fake)
    one = ev._everyday(action="currency", amount=10, source="usd", target="inr", start="3 Nov 2026")
    assert "On 2026-11-03: 10.00 USD = 947.50 INR" in one and "frankfurter" not in one.lower()
    many = ev._everyday(action="currency", source="USD", target="INR", start="2026-12-01", end="2026-12-02")
    assert "- 2026-12-02: 93.0000" in many and "Low 92.5000, high 93.0000" in many and "+0.54%" in many


def test_a_region_is_not_a_far_away_city(monkeypatch):
    def fake(url, params=None, ttl=600.0):
        if "geocoding" in url:
            return {"results": [{"name": "Genoa", "country": "Italy", "latitude": 44.4, "longitude": 8.9, "timezone": "Europe/Rome", "population": 580097}]}
        if "photon" in url:
            return {"features": [{"properties": {"name": "Goa", "country": "India", "type": "state"}, "geometry": {"coordinates": [74.08, 15.3]}}]}
        return {"timezone": "Asia/Kolkata"}
    monkeypatch.setattr(ev, "_get", fake)
    assert ev._place("Goa")["country"] == "India"


def test_weather_for_several_places_is_one_call(net):
    out = ev._everyday(action="weather", places=["Pune", "Pune, Nowhere"])
    assert out.count("Weather in") == 2


FARE = ('<div aria-label="From 3223 Indian rupees. Nonstop flight with IndiGo. Leaves Kempegowda at 6:10\u202fAM on Sunday, January 10 and '
        'arrives at Dabolim at 7:30\u202fAM on Sunday, January 10. Total duration 1 hr 20 min.   Select flight"></div>'
        '<div aria-label="From 2900 Indian rupees. 1 stop flight with Air India. Leaves Kempegowda at 9:00\u202fPM on Sunday, January 10 and '
        'arrives at Dabolim at 1:30\u202fAM on Monday, January 11. Total duration 4 hr 30 min. Layover (1 of 1) is a 2 hr layover at Mumbai.   Select"></div>')


def test_flights_sorts_filters_and_links(monkeypatch):
    from orchestrator.tools import _everyday_live as live

    pages = ["<html>not yet</html>", FARE]
    monkeypatch.setattr(live.time, "sleep", lambda s: None)
    monkeypatch.setattr(live.requests, "get", lambda *a, **k: type("R", (), {"text": pages.pop(0) if pages else "x"})())
    live._seen.clear()
    out = ev._everyday(action="flights", origin="Bangalore", destination="Goa", start="2031-01-10")
    assert out.index("INR 2,900 Air India") < out.index("INR 3,223 IndiGo") and "google.com/travel/flights" in out
    assert "Cheapest" not in out and "layover 2 hr at Mumbai" in out
    direct = ev._everyday(action="flights", origin="Bangalore", destination="Goa", start="2031-01-10", kind="nonstop")   # remembered, no fetch
    assert "IndiGo" in direct and "Air India" not in direct
    assert ev._everyday(action="flights", origin="A", destination="B", start="2020-01-10").startswith("error:")
    gone = ev._everyday(action="flights", origin="X", destination="Y", start="2031-01-10")
    assert gone.startswith("error:") and "Link to the live results" in gone


def test_cricket_puts_big_live_matches_first(monkeypatch):
    def ev_(name, summary): return {"name": name, "summary": summary, "date": "2026-12-15T05:00:00Z", "competitors": [{"displayName": name.split(" v ")[0], "score": "182/4"}]}
    monkeypatch.setattr(ev, "_get", lambda *a, **k: {"sports": [{"leagues": [
        {"name": "Plunket Shield", "events": [ev_("Otago v Canterbury", "Live")]}, {"name": "Tour", "events": [ev_("India v England", "Live")]}]}]})
    out = ev._everyday(action="scores", league="cricket")
    assert out.index("India v England") < out.index("Otago")
    assert "India v England" in ev._everyday(action="scores", league="cricket", team="India vs England")
    assert "No cricket match between" in ev._everyday(action="scores", league="cricket", team="India vs Australia")


def test_one_flights_live_status(monkeypatch):
    import json as j
    from orchestrator.tools import _everyday_live as live

    flight = {"status": {"statusCode": "L", "status": "Arrived", "statusDescription": "Delayed by 30m"},
              "schedule": {"scheduledDeparture": "2026-12-15T20:45:00.000", "estimatedActualDeparture": "2026-12-15T21:07:00.000", "estimatedActualDepartureTitle": "Actual",
                           "scheduledArrival": "2026-12-15T22:25:00.000", "estimatedActualArrival": "2026-12-15T22:55:00.000", "estimatedActualArrivalTitle": "Actual"},
              "departureAirport": {"city": "Surat", "iata": "STV", "times": {"scheduled": {"timezone": "IST"}}},
              "arrivalAirport": {"city": "Delhi", "iata": "DEL", "terminal": "2", "baggage": "01", "times": {"scheduled": {"timezone": "IST"}}}}
    page = '<script id="__NEXT_DATA__" type="application/json">' + j.dumps({"props": {"initialState": {"flightTracker": {"flight": flight}}}}) + "</script>"
    asked = []
    monkeypatch.setattr(live.requests, "get", lambda u, **k: asked.append(u) or type("R", (), {"text": page})())
    live._tracked.clear()
    out = ev._everyday(action="flight_status", symbol="6e-2709")
    assert asked == ["https://www.flightstats.com/v2/flight-tracker/6E/2709"]
    assert "Delayed by 30m" in out and "actual Tue 15 Dec 22:55 IST" in out and "baggage belt 01" in out
    assert ev._everyday(action="flight_status", symbol="the flight").startswith("error:")


def test_gold_and_fuel_rates_by_city(monkeypatch):
    page = ('<meta name="description" content="Gold Rate in Surat Today (16 December 2026)"><div>22k Gold ₹ 12,540/gm Crude Oil $ 95.46 USD ₹ 93.98 Home Gold Rates '
            "Today's gold price in Surat stands at ₹12,796 per gram for 24 karat gold (99.9% purity), ₹11,730 per gram for 22 karat gold (91.6% purity). Surat is known for diamonds.</div>")
    asked = []
    from orchestrator.tools import _everyday_live as live
    monkeypatch.setattr(live, "_page", lambda u, ttl: asked.append(u) or page)
    out = ev._everyday(action="rates", topic="gold", place="Surat")
    assert asked == ["https://www.goodreturns.in/gold-rates/surat.html"]
    assert "16 December 2026" in out and "₹12,796 per gram" in out and "12,540" not in out
    assert ev._everyday(action="rates", topic="onions").startswith("error:")

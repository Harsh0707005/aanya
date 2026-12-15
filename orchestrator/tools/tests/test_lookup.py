"""Saved lookups: picking values, running, caching, running many at once, probing, safety."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as HTTPServer

import pytest

from orchestrator import lookups, net_guard
from orchestrator.tools import policy, registry
import orchestrator.tools.lookup  # noqa: F401  (registers the tool)

HITS = {"n": 0}


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        HITS["n"] += 1
        if self.path.startswith("/slow"):
            time.sleep(0.4)
        if self.path.startswith("/gone"):
            self.send_response(404); self.end_headers(); return
        if self.path.startswith("/page"):
            body = (b'<html><title>Fares</title><script id="__NEXT_DATA__" type="application/json">'
                    b'{"props":{"fares":[1,2]}}</script><script>fetch("/api/v2/fares?x=1")</script></html>')
            ctype = "text/html"
        elif self.path.startswith("/text"):
            body, ctype = b"<p>Price: <b>Rs 7,706</b> today</p><p>Price: <b>Rs 8,100</b></p>", "text/html"
        else:
            body = json.dumps({"data": {"items": [
                {"price": {"total": 7706}, "carrier": {"name": "IndiGo"}},
                {"price": {"total": 7763}, "carrier": {"name": "Air India Express"}}]},
                "q": self.path}).encode()
            ctype = "application/json"
        self.send_response(200); self.send_header("Content-Type", ctype); self.end_headers(); self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); got = self.rfile.read(n)
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps({"echo": json.loads(got)}).encode())


@pytest.fixture(scope="module")
def base():
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    lookups.clear_cache(); HITS["n"] = 0
    monkeypatch.setattr(net_guard, "applies", lambda: False)


def recipe(base, **kw):
    r = {"name": "fares_test", "description": "cheapest fares for a route (test)",
         "params": {"route": {"description": "route code"}},
         "request": {"method": "GET", "url": base + "/api/{route}"},
         "extract": {"format": "json", "list": "data.items[*]",
                     "fields": {"price": "price.total", "airline": "carrier.name"}},
         "cache_seconds": 60}
    r.update(kw)
    return r


def test_pick_paths():
    d = {"a": {"b": [{"c": 1}, {"c": 2}]}}
    assert lookups.pick(d, "a.b[1].c") == 2
    assert lookups.pick(d, "a.b[*].c") == [1, 2]
    assert lookups.pick(d, "a.x") is None
    assert lookups.pick(d, "a.b[5]") is None


def test_validation_rules(base):
    assert lookups.validate(recipe(base)) is None
    assert "name" in lookups.validate(recipe(base, name="Bad Name"))
    assert "secrets" in lookups.validate(recipe(base, request={"url": base, "headers": {"Authorization": "Bearer x"}}))
    assert "placeholders" in lookups.validate(recipe(base, params={}))
    assert "regex" in lookups.validate(recipe(base, extract={"format": "regex", "regex": [{"pattern": "("}]}))
    assert "http" in lookups.validate(recipe(base, request={"url": "ftp://x"}))


def test_run_extracts_and_caches(base):
    r = recipe(base)
    out = lookups.run(r, {"route": "DEL-BOM"})
    assert out["ok"] and out["cached"] is False
    assert out["data"]["items"] == [{"price": 7706, "airline": "IndiGo"}, {"price": 7763, "airline": "Air India Express"}]
    again = lookups.run(r, {"route": "DEL-BOM"})
    assert again["cached"] is True and HITS["n"] == 1          # second one never left the building
    lookups.run(r, {"route": "DEL-BOM"}, fresh=True)
    assert HITS["n"] == 2
    lookups.run(r, {"route": "BOM-DEL"})                          # different params, different answer
    assert HITS["n"] == 3


def test_values_are_url_encoded_and_missing_params_reported(base):
    r = recipe(base)
    lookups.run(r, {"route": "a b/c"}, fresh=True)
    assert lookups.run(r, {})["error"].startswith("missing parameter")


def test_regex_and_text_formats(base):
    r = recipe(base, request={"url": base + "/text"}, params={},
               extract={"format": "regex", "regex": [{"name": "prices", "pattern": r"Rs ([\d,]+)"}]})
    assert lookups.run(r, {})["data"] == {"prices": ["7,706", "8,100"]}
    t = recipe(base, request={"url": base + "/text"}, params={}, extract={"format": "text"})
    assert "Price: Rs 7,706" in lookups.run(t, {})["data"]


def test_post_with_json_body(base):
    r = recipe(base, request={"method": "POST", "url": base + "/x", "body": {"from": "{route}"}},
               extract={"format": "json", "fields": {"sent": "echo.from"}})
    assert lookups.run(r, {"route": "DEL"})["data"] == {"sent": "DEL"}


def test_failures_say_what_happened(base):
    assert "404" in lookups.run(recipe(base, request={"url": base + "/gone"}, params={}), {})["error"]
    bad = recipe(base, extract={"format": "json", "list": "nothing[*]", "fields": {"x": "y"}})
    assert "nothing matched" in lookups.run(bad, {"route": "A"})["error"]


def test_run_many_is_parallel(base, monkeypatch):
    r = recipe(base, request={"url": base + "/slow/{route}"}, cache_seconds=0)
    monkeypatch.setattr(lookups, "get", lambda n: r)
    monkeypatch.setattr(lookups, "_record", lambda *a: None)
    t0 = time.time()
    res = lookups.run_many([{"name": "fares_test", "params": {"route": c}} for c in "ABCD"])
    assert all(x["ok"] for x in res) and time.time() - t0 < 1.2      # four 0.4 s calls, not 1.6 s


def test_probe_finds_embedded_json_and_endpoints(base):
    out = lookups.probe(base + "/page")
    assert "__NEXT_DATA__" in out and "fares" in out
    assert "/api/v2/fares" in out
    assert "this IS JSON" in lookups.probe(base + "/api/x")


def test_shared_server_cannot_be_pointed_at_its_own_network(base, monkeypatch):
    monkeypatch.setattr(net_guard, "applies", lambda: True)
    out = lookups.run(recipe(base), {"route": "A"}, fresh=True)
    assert out["ok"] is False and "may not be fetched" in out["error"]
    assert "may not be fetched" in lookups.probe(base + "/page")


def test_registered_as_a_platform_tool_that_runs_in_parallel():
    t = registry._REGISTRY["lookup"]
    assert t.parallel_safe is True and policy.classify(t) == policy.PLATFORM


def test_store_roundtrip_and_prompt_block(base):
    import os
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("needs a database")
    name = "zz_lookup_test"
    try:
        assert lookups.save(recipe(base, name=name)) is None
        assert lookups.get(name)["description"].startswith("cheapest")
        assert lookups.save(recipe(base, name=name, description="replaced description here")) is None
        assert [r["name"] for r in lookups.list_all()].count(name) == 1
        assert name in lookups.prompt_block()
        out = registry._REGISTRY["lookup"].handler(action="run", name=name, params={"route": "A"})
        assert '"ok": true' in out and "IndiGo" in out
        assert lookups.forget(name) and lookups.get(name) is None
    finally:
        lookups.forget(name)


def test_regex_rows_stay_aligned_and_embedded_data_is_read(base):
    page = recipe(base, request={"url": base + "/rows"}, params={}, extract={"format": "regex", "regex": [
        {"name": "fares", "pattern": r'From (\d+) rupees\. (\w+) with ([^.]+)\.', "names": ["price", "stops", "airline"]}]})
    out = lookups.extract('x From 7706 rupees. Nonstop with IndiGo. y From 8174 rupees. Nonstop with Air India. z', page["extract"])
    assert out["fares"] == [{"price": "7706", "stops": "Nonstop", "airline": "IndiGo"},
                            {"price": "8174", "stops": "Nonstop", "airline": "Air India"}]
    blob = "AF_init({key: 'ds:1', data:[null,,[['6E','IndiGo'],[7706]],'a]b',],}); more"
    got = lookups.extract(blob, {"format": "embedded", "marker": "data:", "list": "[2][*]", "fields": {"v": "[0]"}})
    assert got["items"] == [{"v": "6E"}, {"v": 7706}]
    assert lookups.validate(recipe(base, extract={"format": "embedded"})) is not None   # marker required

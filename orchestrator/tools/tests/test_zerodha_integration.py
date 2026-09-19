"""Hermetic tests for zerodha_integration — no live orders, mocked HTTP where needed."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from orchestrator.tools import zerodha_integration as zi
from orchestrator.tools.registry import get_schemas, registered_names


API_KEY = "test_api_key_1234"
API_SECRET = "abcdSECRET_secret_value_wxyz1234"
ACCOUNT = "aanya"


@pytest.fixture
def aanya_home(tmp_path, monkeypatch):
    """Isolate all ~/.aanya writes under tmp_path."""
    home = tmp_path / "home"
    aanya = home / ".aanya"
    aanya.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(zi, "_AANYA_DIR", aanya)
    monkeypatch.setattr(zi, "_INSTRUMENTS_CACHE", aanya / "zerodha_instruments.csv")
    monkeypatch.setattr(zi, "_WEBHOOK_LOG", aanya / "zerodha_webhooks.log")
    # Ensure webhook singleton is clean between tests
    if zi._webhook_server is not None:
        try:
            zi._webhook_stop()
        except Exception:
            pass
    zi._webhook_server = None
    zi._webhook_thread = None
    zi._webhook_cfg = {}
    return aanya


@pytest.fixture
def creds_file(aanya_home):
    path = aanya_home / f"zerodha_{ACCOUNT}.json"
    path.write_text(
        json.dumps(
            {
                "api_key": API_KEY,
                "api_secret": API_SECRET,
                "redirect_url": "http://127.0.0.1:8765/callback",
                "app_name": "aanya",
            }
        ),
        encoding="utf-8",
    )
    return path


def _parse(result: str) -> dict:
    return json.loads(result)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_tool_registered_with_action_enum():
    assert "zerodha_integration" in registered_names()
    schema = get_schemas(["zerodha_integration"])[0]
    assert schema["name"] == "zerodha_integration"
    assert "action" in schema["parameters"]["required"]
    enum = schema["parameters"]["properties"]["action"]["enum"]
    for needed in (
        "list_accounts",
        "login_url",
        "login",
        "exchange",
        "holdings",
        "margins",
        "positions",
        "place_order",
        "gtt_list",
        "historical",
        "ltp",
        "quote",
        "stream_ticks",
        "capabilities",
        "webhook_start",
        "webhook_stop",
        "mf_holdings",
        "exit_position",
        "place_gtt",
    ):
        assert needed in enum


# ---------------------------------------------------------------------------
# 1. Credential loading + secret masking
# ---------------------------------------------------------------------------


def test_credential_loading_masks_secret(creds_file, aanya_home):
    out = zi._zerodha_integration(action="login_status", account_name=ACCOUNT)
    data = _parse(out)
    assert data["has_credentials"] is True
    assert data["api_key"] == API_KEY
    assert data["api_secret_masked"] == zi._mask_secret(API_SECRET)
    assert API_SECRET not in out
    assert data["api_secret_masked"].startswith("abcd")
    assert data["api_secret_masked"].endswith("1234") or "..." in data["api_secret_masked"]


def test_missing_creds_names_paths(aanya_home):
    out = zi._zerodha_integration(action="login_url", account_name="missingacct")
    assert out.startswith("error:")
    assert "zerodha_missingacct.json" in out
    assert "ZERODHA_MISSINGACCT_API_KEY" in out


def test_list_accounts_discovers_file(creds_file, aanya_home):
    out = zi._zerodha_integration(action="list_accounts")
    data = _parse(out)
    names = {a["account_name"] for a in data["accounts"]}
    assert ACCOUNT in names
    acct = next(a for a in data["accounts"] if a["account_name"] == ACCOUNT)
    assert API_SECRET not in out
    assert "..." in acct["api_secret_masked"]


# ---------------------------------------------------------------------------
# 2. login_url format
# ---------------------------------------------------------------------------


def test_login_url_contains_api_key(creds_file):
    out = zi._zerodha_integration(action="login_url", account_name=ACCOUNT)
    data = _parse(out)
    assert data["login_url"].startswith("https://kite.trade/connect/login?")
    assert f"api_key={API_KEY}" in data["login_url"]
    assert "v=3" in data["login_url"]
    assert data["api_secret_masked"] == zi._mask_secret(API_SECRET)


def test_login_opens_chrome(creds_file):
    with patch("orchestrator.tools.zerodha_integration.subprocess.Popen") as popen:
        popen.return_value = MagicMock()
        out = zi._zerodha_integration(action="login", account_name=ACCOUNT)
    data = _parse(out)
    assert data["opened_in_chrome"] is True
    assert API_KEY in data["login_url"]
    args = popen.call_args[0][0]
    assert args[0] == "open"
    assert args[1] == "-a"
    assert args[2] == "Google Chrome"


# ---------------------------------------------------------------------------
# 3. Checksum
# ---------------------------------------------------------------------------


def test_checksum_sha256(creds_file):
    token = "req_token_abc"
    expected = hashlib.sha256(f"{API_KEY}{token}{API_SECRET}".encode()).hexdigest()
    assert zi._checksum(API_KEY, token, API_SECRET) == expected


# ---------------------------------------------------------------------------
# 4. Order payload validation
# ---------------------------------------------------------------------------


def test_order_payload_market_ok():
    p = zi._build_order_payload(
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="BUY",
        quantity=10,
        product="CNC",
        order_type="MARKET",
    )
    assert isinstance(p, dict)
    assert p["order_type"] == "MARKET"
    assert "price" not in p
    assert p["quantity"] == 10


def test_order_payload_market_rejects_price():
    err = zi._build_order_payload(
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="BUY",
        quantity=10,
        order_type="MARKET",
        price=1500,
    )
    assert isinstance(err, str)
    assert "must not carry a price" in err


def test_order_payload_limit_requires_price():
    err = zi._build_order_payload(
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="BUY",
        quantity=10,
        order_type="LIMIT",
    )
    assert "require price" in err


def test_order_payload_limit_ok():
    p = zi._build_order_payload(
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="BUY",
        quantity=10,
        order_type="LIMIT",
        price=1500.5,
    )
    assert p["price"] == 1500.5


def test_order_payload_sl_requires_trigger_and_price():
    err = zi._build_order_payload(
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="SELL",
        quantity=5,
        order_type="SL",
        price=1400,
    )
    assert "trigger_price" in err
    err2 = zi._build_order_payload(
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="SELL",
        quantity=5,
        order_type="SL-M",
    )
    assert "trigger_price" in err2


def test_order_payload_sl_ok():
    p = zi._build_order_payload(
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="SELL",
        quantity=5,
        order_type="SL",
        price=1400,
        trigger_price=1410,
    )
    assert p["trigger_price"] == 1410.0


def test_order_payload_rejects_bad_qty_and_long_tag():
    assert "positive integer" in zi._build_order_payload(
        exchange="NSE", tradingsymbol="INFY", transaction_type="BUY", quantity=0
    )
    assert "positive integer" in zi._build_order_payload(
        exchange="NSE", tradingsymbol="INFY", transaction_type="BUY", quantity="x"
    )
    assert "20 characters" in zi._build_order_payload(
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="BUY",
        quantity=1,
        tag="x" * 21,
    )


def test_place_order_refused_without_confirm(creds_file, aanya_home):
    # Seed a fake token so we get past auth
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY, "user_id": "XX"})
    out = zi._zerodha_integration(
        action="place_order",
        account_name=ACCOUNT,
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="BUY",
        quantity=10,
        product="CNC",
        order_type="MARKET",
        confirm=False,
    )
    assert out.startswith("refused:")
    assert "confirm=true" in out


def test_place_order_validates_before_send(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY, "user_id": "XX"})
    out = zi._zerodha_integration(
        action="place_order",
        account_name=ACCOUNT,
        confirm=True,
        exchange="NSE",
        tradingsymbol="INFY",
        transaction_type="BUY",
        quantity=10,
        order_type="MARKET",
        price=100,
    )
    assert "must not carry a price" in out


# ---------------------------------------------------------------------------
# 5. request_token extraction from callback URL
# ---------------------------------------------------------------------------


def test_parse_request_token_from_callback_url():
    url = "http://127.0.0.1:8765/callback?request_token=abc123&action=login&status=success"
    token, fail = zi._parse_request_token(url)
    assert fail is None
    assert token == "abc123"


def test_parse_request_token_failure_status():
    url = "http://127.0.0.1:8765/callback?request_token=x&action=login&status=failure"
    token, fail = zi._parse_request_token(url)
    assert token is None
    assert fail and "login failed" in fail


def test_exchange_parses_callback_and_posts(creds_file, aanya_home):
    url = "http://127.0.0.1:8765/callback?request_token=abc123&action=login&status=success"
    expected_cs = zi._checksum(API_KEY, "abc123", API_SECRET)

    def fake_api(method, path, **kwargs):
        assert method == "POST"
        assert path == "/session/token"
        assert kwargs["data"]["checksum"] == expected_cs
        assert kwargs["data"]["request_token"] == "abc123"
        return {"access_token": "ACCESS123", "user_id": "AB1234"}

    with patch.object(zi, "_api", side_effect=fake_api):
        out = zi._zerodha_integration(
            action="exchange",
            account_name=ACCOUNT,
            request_token=url,
        )
    data = _parse(out)
    assert data["exchanged"] is True
    assert data["user_id"] == "AB1234"
    tok = zi._load_token(ACCOUNT)
    assert tok["access_token"] == "ACCESS123"


# ---------------------------------------------------------------------------
# Concrete reads (mocked API)
# ---------------------------------------------------------------------------


def test_holdings_and_pnl(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})
    holdings = [
        {
            "tradingsymbol": "INFY",
            "exchange": "NSE",
            "quantity": 10,
            "average_price": 1400,
            "last_price": 1500,
            "pnl": 1000,
            "day_change": 5,
            "day_change_percentage": 0.3,
        }
    ]
    with patch.object(zi, "_api", return_value=holdings):
        out = zi._zerodha_integration(action="holdings", account_name=ACCOUNT)
    data = _parse(out)
    assert data["pnl_summary"][0]["pnl"] == 1000
    assert data["pnl_summary"][0]["tradingsymbol"] == "INFY"


def test_margins_and_positions(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})

    def fake_api(method, path, **kwargs):
        if path == "/user/margins":
            return {"equity": {"available": {"live_balance": 50000}}}
        if path == "/portfolio/positions":
            return {"net": [], "day": []}
        raise AssertionError(path)

    with patch.object(zi, "_api", side_effect=fake_api):
        m = _parse(zi._zerodha_integration(action="margins", account_name=ACCOUNT))
        p = _parse(zi._zerodha_integration(action="positions", account_name=ACCOUNT))
    assert "equity" in m
    assert "net" in p


def test_gtt_list(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})
    with patch.object(zi, "_api", return_value=[{"id": 1, "status": "active"}]):
        out = zi._zerodha_integration(action="gtt_list", account_name=ACCOUNT)
    assert "active" in out


def test_ltp_quote_multi(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})
    captured = {}

    def fake_api(method, path, **kwargs):
        captured["path"] = path
        captured["params"] = kwargs.get("params")
        return {"NSE:INFY": {"last_price": 1}}

    with patch.object(zi, "_api", side_effect=fake_api):
        out = zi._zerodha_integration(
            action="ltp",
            account_name=ACCOUNT,
            instruments=["NSE:INFY", "NSE:SBIN", "NFO:NIFTY25OCT24000CE"],
        )
    data = _parse(out)
    assert len(data["instruments"]) == 3
    assert captured["path"] == "/quote/ltp"
    assert ("i", "NSE:INFY") in captured["params"]


def test_historical_resolves_symbol(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})
    row = {
        "instrument_token": "408065",
        "exchange": "NSE",
        "tradingsymbol": "INFY",
        "name": "INFOSYS",
        "expiry": "",
        "strike": "0",
        "instrument_type": "EQ",
        "lot_size": "1",
        "tick_size": "0.05",
    }
    with patch.object(zi, "_resolve_symbol_row", return_value=row), patch.object(
        zi, "_api", return_value={"candles": [[1, 2, 3, 4, 5, 6]]}
    ) as api:
        out = zi._zerodha_integration(
            action="historical",
            account_name=ACCOUNT,
            symbol="INFY",
            interval="day",
            from_date="2026-08-01",
            to_date="2026-09-01",
        )
    data = _parse(out)
    assert data["instrument_token"] == 408065
    assert api.call_args[0][1].endswith("/408065/day")


def test_historical_tier_message(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})
    with patch.object(zi, "_resolve_symbol_row", return_value={"instrument_token": "1", "tradingsymbol": "INFY", "exchange": "NSE", "instrument_type": "EQ"}), patch.object(
        zi,
        "_api",
        side_effect=RuntimeError(
            "Blocked by your Kite Connect plan: historical candle data requires the paid Connect tier. "
            "The code path is implemented and will work as soon as you upgrade — no rebuild needed."
        ),
    ):
        out = zi._zerodha_integration(
            action="historical",
            account_name=ACCOUNT,
            symbol="NSE:INFY",
            interval="day",
        )
    assert out.startswith("Blocked by your Kite Connect plan")
    assert "historical" in out.lower()


def test_token_expired_message():
    msg = zi._classify_kite_error(
        403, {"status": "error", "error_type": "TokenException", "message": "Incorrect `api_key` or `access_token`."}
    )
    assert "expired or invalid" in msg
    assert "exchange" in msg


def test_stream_ticks_mocked(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})
    with patch.object(
        zi,
        "_stream_ticks",
        return_value=zi._ok({"tick_count": 0, "ticks": [], "note": "mocked"}),
    ):
        out = zi._zerodha_integration(
            action="stream_ticks",
            account_name=ACCOUNT,
            instruments="NSE:INFY",
            duration_seconds=1,
        )
    assert "tick_count" in out


# ---------------------------------------------------------------------------
# 7. capabilities does not raise
# ---------------------------------------------------------------------------


def test_capabilities_no_token(creds_file, aanya_home):
    out = zi._zerodha_integration(action="capabilities", account_name=ACCOUNT)
    data = _parse(out)
    assert data["account_name"] == ACCOUNT
    checks = {r["check"]: r["status"] for r in data["probe"]}
    assert checks["credentials"] == "OK"
    assert checks["historical"] == "SKIP"


def test_capabilities_no_creds(aanya_home):
    out = zi._zerodha_integration(action="capabilities", account_name="nobody")
    data = _parse(out)
    assert data["probe"][0]["status"] == "FAIL"


def test_capabilities_with_token_handles_failures(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})
    with patch.object(zi, "_ensure_instruments", side_effect=RuntimeError("boom")), patch.object(
        zi, "_api", side_effect=RuntimeError("Blocked by your Kite Connect plan: x")
    ), patch.object(zi, "_stream_ticks", return_value="Blocked by your Kite Connect plan: ws"):
        out = zi._zerodha_integration(action="capabilities", account_name=ACCOUNT)
    data = _parse(out)
    assert len(data["probe"]) >= 4
    assert all("status" in r for r in data["probe"])


# ---------------------------------------------------------------------------
# 6. Webhooks
# ---------------------------------------------------------------------------


def test_webhook_receiver_end_to_end(creds_file, aanya_home):
    # Free port
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    secret = "tv-test-secret"
    out = zi._zerodha_integration(
        action="webhook_start",
        account_name=ACCOUNT,
        port=port,
        secret=secret,
        allow_live_orders=False,
    )
    data = _parse(out)
    assert data["started"] is True
    assert str(port) in data["postback_url"]
    assert secret in data["tv_alert_url"]
    assert "localhost" in data["note"].lower() or "127.0.0.1" in data["note"]

    # Give server a moment
    time.sleep(0.15)

    order_id = "123456"
    order_timestamp = "2026-09-18 12:00:00"
    good_cs = hashlib.sha256(f"{order_id}{order_timestamp}{API_SECRET}".encode()).hexdigest()
    bad_cs = "0" * 64

    r1 = requests.post(
        f"http://127.0.0.1:{port}/kite/postback",
        data={
            "order_id": order_id,
            "order_timestamp": order_timestamp,
            "checksum": good_cs,
            "status": "COMPLETE",
        },
        timeout=5,
    )
    assert r1.status_code == 200
    assert r1.json()["checksum_status"] == "VERIFIED"

    r2 = requests.post(
        f"http://127.0.0.1:{port}/kite/postback",
        data={
            "order_id": order_id,
            "order_timestamp": order_timestamp,
            "checksum": bad_cs,
            "status": "COMPLETE",
        },
        timeout=5,
    )
    assert r2.status_code == 200
    assert r2.json()["checksum_status"] == "CHECKSUM MISMATCH"

    # Valid TV text alert — dry-run (allow_live_orders=False)
    placed = {"called": False}

    def spy_place(**kwargs):
        if kwargs.get("action") == "place_order":
            placed["called"] = True
            return "should not place"
        # Allow recursive status etc. — but webhook calls place_order only when live
        return zi._ok({"ok": True})

    r3 = requests.post(
        f"http://127.0.0.1:{port}/kite/tv/{secret}",
        data="BUY INFY 10",
        headers={"Content-Type": "text/plain"},
        timeout=5,
    )
    assert r3.status_code == 200
    body3 = r3.json()
    assert "dry-run" in body3["result"]
    assert "INFY" in body3["result"]

    # Wrong secret must NOT place
    with patch.object(zi, "_zerodha_integration", side_effect=spy_place):
        r4 = requests.post(
            f"http://127.0.0.1:{port}/kite/tv/WRONG_SECRET",
            data="BUY INFY 10",
            headers={"Content-Type": "text/plain"},
            timeout=5,
        )
    assert r4.status_code == 403
    assert placed["called"] is False

    log = zi._zerodha_integration(action="webhook_log", account_name=ACCOUNT)
    assert "VERIFIED" in log
    assert "CHECKSUM MISMATCH" in log
    assert "tv_alert" in log
    assert "wrong_or_missing_secret" in log

    stop = _parse(zi._zerodha_integration(action="webhook_stop"))
    assert stop["stopped"] is True


def test_tv_text_to_order_parser():
    spec = zi._tv_text_to_order("BUY INFY 10")
    assert spec["transaction_type"] == "BUY"
    assert spec["tradingsymbol"] == "INFY"
    assert spec["quantity"] == 10
    assert spec["order_type"] == "MARKET"


# ---------------------------------------------------------------------------
# Write gating + unknown action list
# ---------------------------------------------------------------------------


def test_unknown_action_lists_all():
    out = zi._zerodha_integration(action="not_a_real_action")
    assert "place_order" in out
    assert "webhook_start" in out
    assert "capabilities" in out


def test_exit_position_flat(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})
    with patch.object(
        zi,
        "_api",
        return_value={"net": [{"exchange": "NSE", "tradingsymbol": "INFY", "quantity": 0, "product": "CNC"}]},
    ):
        out = zi._zerodha_integration(
            action="exit_position",
            account_name=ACCOUNT,
            confirm=True,
            exchange="NSE",
            tradingsymbol="INFY",
        )
    data = _parse(out)
    assert data["exited"] is False
    assert "flat" in data["message"].lower() or "nothing" in data["message"].lower()


def test_mf_holdings_mocked(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})
    with patch.object(zi, "_api", return_value=[{"tradingsymbol": "INF204K01AA7", "quantity": 1}]):
        out = zi._zerodha_integration(action="mf_holdings", account_name=ACCOUNT)
    assert "INF204K01AA7" in out


def test_resolve_instrument_mocked(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})
    with patch.object(
        zi,
        "_resolve_symbol_row",
        return_value={
            "instrument_token": "408065",
            "exchange": "NSE",
            "tradingsymbol": "INFY",
            "name": "INFOSYS",
            "expiry": "",
            "strike": "0",
            "instrument_type": "EQ",
            "lot_size": "1",
            "tick_size": "0.05",
        },
    ):
        out = zi._zerodha_integration(
            action="resolve_instrument", account_name=ACCOUNT, symbol="NSE:INFY"
        )
    data = _parse(out)
    assert data["instrument_token"] == 408065


def test_funds_alias(creds_file, aanya_home):
    zi._save_token(ACCOUNT, {"access_token": "tok", "api_key": API_KEY})
    with patch.object(zi, "_api", return_value={"equity": {}}) as api:
        zi._zerodha_integration(action="funds", account_name=ACCOUNT)
    assert api.call_args[0][1] == "/user/margins"


# ---------------------------------------------------------------------------
# Instrument key normalization (spaces in index symbols)
# ---------------------------------------------------------------------------


def test_normalize_instruments_keeps_spaces_in_symbols():
    assert zi._normalize_instruments("NSE:NIFTY 50") == ["NSE:NIFTY 50"]
    assert zi._normalize_instruments("NSE:INDIA VIX") == ["NSE:INDIA VIX"]
    assert zi._normalize_instruments(["NSE:NIFTY 50", "NSE:NIFTY BANK"]) == [
        "NSE:NIFTY 50",
        "NSE:NIFTY BANK",
    ]
    assert zi._normalize_instruments("NSE:NIFTY 50,NSE:RELIANCE") == [
        "NSE:NIFTY 50",
        "NSE:RELIANCE",
    ]
    assert zi._normalize_instruments("NSE:RELIANCE") == ["NSE:RELIANCE"]
    assert zi._normalize_instruments("  NSE:NIFTY 50 , NSE:RELIANCE  ") == [
        "NSE:NIFTY 50",
        "NSE:RELIANCE",
    ]


def test_exact_instrument_matches_exchange_and_name(tmp_path):
    csv_path = tmp_path / "instruments.csv"
    csv_path.write_text(
        "instrument_token,exchange,tradingsymbol,name,instrument_type,segment\n"
        "256265,NSE,NIFTY 50,NIFTY 50,EQ,INDICES\n"
        "999001,BSE,NIFTY 50,NIFTY 50,EQ,INDICES\n"
        "738561,NSE,RELIANCE,RELIANCE INDUSTRIES,EQ,NSE\n"
        "111,NSE,FOO,NIFTY 50 LOOKALIKE,EQ,NSE\n",
        encoding="utf-8",
    )
    nse = zi._exact_instrument_matches(csv_path, "NSE", "NIFTY 50")
    assert len(nse) == 1
    assert nse[0]["instrument_token"] == "256265"
    assert nse[0]["exchange"] == "NSE"
    # name-only exact match (tradingsymbol differs)
    by_name = zi._exact_instrument_matches(csv_path, "NSE", "RELIANCE INDUSTRIES")
    assert len(by_name) == 1
    assert by_name[0]["tradingsymbol"] == "RELIANCE"
    # must NOT fuzzy-match a lookalike name
    assert zi._exact_instrument_matches(csv_path, "NSE", "NIFTY 50 LOOK") == []
    # ambiguous across exchanges when exchange omitted
    both = zi._exact_instrument_matches(csv_path, "", "NIFTY 50")
    assert {r["exchange"] for r in both} == {"NSE", "BSE"}

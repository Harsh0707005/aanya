"""Full Zerodha Kite Connect v3 integration (multi-account, confirm-gated writes).

Credentials resolve from ~/.aanya/zerodha_{account}.json then env fallbacks.
Access tokens cache at ~/.aanya/zerodha_token_{account}.json (daily expiry ~07:30 IST).
Never echoes api_secret; masks as abcd...wxyz.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

from .base import Tool
from .. import credentials
from .registry import register

_API_BASE = "https://api.kite.trade"
_LOGIN_BASE = "https://kite.trade/connect/login"
_WS_URL = "wss://ws.kite.trade"
_DEFAULT_ACCOUNT = "aanya"
_AANYA_DIR = credentials.UserDataDir("")  # ~/.aanya for the owner; ~/.aanya/users/<uuid> per user in production
_INSTRUMENTS_CACHE = _AANYA_DIR / "zerodha_instruments.csv"
_WEBHOOK_LOG = _AANYA_DIR / "zerodha_webhooks.log"
_DEFAULT_WEBHOOK_PORT = 8766
_TIMEOUT = 30

_IST = timezone(timedelta(hours=5, minutes=30))

_WRITE_ACTIONS = frozenset(
    {
        "place_order",
        "modify_order",
        "cancel_order",
        "exit_position",
        "convert_position",
        "place_gtt",
        "gtt_delete",
        "mf_place_order",
        "mf_cancel_order",
        "mf_place_sip",
        "mf_cancel_sip",
    }
)

_ACTION_HELP: dict[str, str] = {
    "list_accounts": "Discover configured Zerodha accounts from files/env",
    "capabilities": "Probe which Kite Connect features this app key can use",
    "login_url": "Return the Kite Connect login URL",
    "login": "Open login URL in Chrome and return it for the user to complete",
    "exchange": "Exchange request_token (or full callback URL) for access_token",
    "login_status": "Show whether a cached access token exists and looks valid",
    "logout": "Invalidate the cached access token on Kite",
    "profile": "GET /user/profile",
    "margins": "GET /user/margins (alias: funds)",
    "funds": "Alias for margins",
    "holdings": "GET /portfolio/holdings including P&L fields",
    "positions": "GET /portfolio/positions (net + day)",
    "orders": "GET /orders (current day order book)",
    "order_history": "GET /orders/{order_id}",
    "trades": "GET /trades",
    "order_trades": "GET /orders/{order_id}/trades",
    "order_margins": "POST /margins/orders — margin calculator",
    "basket_margins": "POST /margins/basket",
    "gtt_list": "GET /gtt/triggers (alias: gtts)",
    "gtts": "Alias for gtt_list",
    "gtt_get": "GET /gtt/triggers/{trigger_id}",
    "auction": "GET /portfolio/auction",
    "place_order": "Place an order (requires confirm=true)",
    "modify_order": "Modify an open order (requires confirm=true)",
    "cancel_order": "Cancel an order (requires confirm=true)",
    "exit_position": "Exit a net position with opposite MARKET (requires confirm=true)",
    "convert_position": "Convert position product type (requires confirm=true)",
    "place_gtt": "Place single or two-leg OCO GTT (requires confirm=true)",
    "gtt_delete": "Delete a GTT trigger (requires confirm=true)",
    "instruments": "Fetch/search instrument dump (cached CSV)",
    "resolve_instrument": "Resolve symbol → instrument_token + meta",
    "ltp": "GET /quote/ltp for one or many instruments",
    "quote": "GET /quote for one or many instruments",
    "ohlc": "GET /quote/ohlc for one or many instruments",
    "historical": "GET historical candles (may need paid tier)",
    "stream_ticks": "WebSocket live ticks for a few seconds (may need paid tier)",
    "mf_instruments": "GET /mf/instruments",
    "mf_orders": "GET /mf/orders",
    "mf_order": "GET /mf/orders/{order_id}",
    "mf_place_order": "POST /mf/orders (requires confirm=true)",
    "mf_cancel_order": "DELETE /mf/orders/{order_id} (requires confirm=true)",
    "mf_sips": "GET /mf/sips",
    "mf_place_sip": "POST /mf/sips (requires confirm=true)",
    "mf_cancel_sip": "DELETE /mf/sips/{sip_id} (requires confirm=true)",
    "mf_holdings": "GET /mf/holdings",
    "webhook_start": "Start local Kite postback + TradingView alert receiver",
    "webhook_status": "Status of the local webhook receiver",
    "webhook_stop": "Stop the local webhook receiver",
    "webhook_log": "Tail ~/.aanya/zerodha_webhooks.log",
}

_VALID_ACTIONS = frozenset(_ACTION_HELP)

_ORDER_TYPES = frozenset({"MARKET", "LIMIT", "SL", "SL-M"})
_PRODUCTS = frozenset({"CNC", "MIS", "NRML"})
_TXN = frozenset({"BUY", "SELL"})
_VALIDITY = frozenset({"DAY", "IOC", "TTL"})
_VARIETIES = frozenset({"regular", "amo", "co", "iceberg"})
_INTERVALS = frozenset(
    {
        "minute",
        "3minute",
        "5minute",
        "10minute",
        "15minute",
        "30minute",
        "60minute",
        "day",
    }
)

# ---------------------------------------------------------------------------
# Webhook singleton state
# ---------------------------------------------------------------------------

_webhook_lock = threading.Lock()
_webhook_server: ThreadingHTTPServer | None = None
_webhook_thread: threading.Thread | None = None
_webhook_cfg: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mask_secret(secret: str) -> str:
    s = secret or ""
    if len(s) <= 8:
        return "****"
    return f"{s[:4]}...{s[-4:]}"


def _creds_path(account_name: str) -> Path:
    return _AANYA_DIR / f"zerodha_{account_name}.json"


def _token_path(account_name: str) -> Path:
    return _AANYA_DIR / f"zerodha_token_{account_name}.json"


def _ensure_aanya_dir() -> None:
    _AANYA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(_AANYA_DIR, 0o700)
    except OSError:
        pass


def _chmod600(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_json(path: Path, data: dict[str, Any]) -> None:
    _ensure_aanya_dir()
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    _chmod600(path)


def _env_cred(account: str, suffix: str) -> str:
    key = f"ZERODHA_{account.upper()}_{suffix}"
    return (os.environ.get(key) or "").strip()


def _load_credentials(account_name: str = _DEFAULT_ACCOUNT) -> dict[str, Any] | str:
    """Return {api_key, api_secret, redirect_url, app_name, account_name} or error str."""
    account = (account_name or _DEFAULT_ACCOUNT).strip() or _DEFAULT_ACCOUNT
    path = _creds_path(account)
    data = _load_json(path) or {}
    api_key = (data.get("api_key") or _env_cred(account, "API_KEY")).strip()
    api_secret = (data.get("api_secret") or _env_cred(account, "API_SECRET")).strip()
    redirect_url = (
        data.get("redirect_url") or _env_cred(account, "REDIRECT_URL") or ""
    ).strip()
    app_name = (data.get("app_name") or account).strip()
    if not api_key or not api_secret:
        return (
            f"error: Zerodha credentials missing for account '{account}'. "
            f"Expected file {path} with api_key/api_secret, or env vars "
            f"ZERODHA_{account.upper()}_API_KEY / ZERODHA_{account.upper()}_API_SECRET"
            f" / ZERODHA_{account.upper()}_REDIRECT_URL."
        )
    return {
        "api_key": api_key,
        "api_secret": api_secret,
        "redirect_url": redirect_url,
        "app_name": app_name,
        "account_name": account,
        "creds_path": str(path),
    }


def _discover_accounts() -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    if _AANYA_DIR.is_dir():
        for p in _AANYA_DIR.glob("zerodha_*.json"):
            name = p.name[len("zerodha_") : -len(".json")]
            if name.startswith("token_") or name == "instruments" or "webhook" in name:
                continue
            if name.startswith("instruments"):
                continue
            data = _load_json(p) or {}
            if data.get("api_key"):
                found[name] = {
                    "account_name": name,
                    "source": str(p),
                    "api_key": data.get("api_key"),
                    "api_secret_masked": _mask_secret(str(data.get("api_secret") or "")),
                    "redirect_url": data.get("redirect_url"),
                    "app_name": data.get("app_name"),
                    "has_token_cache": _token_path(name).is_file(),
                }
    for key, value in os.environ.items():
        m = re.match(r"^ZERODHA_(.+)_API_KEY$", key, re.I)
        if not m or not (value or "").strip():
            continue
        name = m.group(1).lower()
        if name in found:
            continue
        secret = _env_cred(name, "API_SECRET")
        found[name] = {
            "account_name": name,
            "source": "env",
            "api_key": value.strip(),
            "api_secret_masked": _mask_secret(secret),
            "redirect_url": _env_cred(name, "REDIRECT_URL"),
            "app_name": name,
            "has_token_cache": _token_path(name).is_file(),
        }
    return sorted(found.values(), key=lambda a: a["account_name"])


def _load_token(account_name: str) -> dict[str, Any] | None:
    return _load_json(_token_path(account_name))


def _save_token(account_name: str, payload: dict[str, Any]) -> None:
    _write_json(_token_path(account_name), payload)


def _clear_token(account_name: str) -> None:
    path = _token_path(account_name)
    if path.is_file():
        try:
            path.unlink()
        except OSError:
            pass


def _checksum(api_key: str, request_token: str, api_secret: str) -> str:
    raw = f"{api_key}{request_token}{api_secret}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _ok(payload: Any) -> str:
    return json.dumps(payload, indent=2, default=str)


def _action_list() -> str:
    lines = ["Available zerodha_integration actions:"]
    for name in sorted(_ACTION_HELP):
        lines.append(f"  - {name}: {_ACTION_HELP[name]}")
    return "\n".join(lines)


def _require_confirm(confirm: Any) -> str | None:
    if confirm is True:
        return None
    if isinstance(confirm, str) and confirm.strip().lower() in {"1", "true", "yes"}:
        return None
    return (
        "refused: write action requires confirm=true. "
        "Re-run with confirm=true only after the user explicitly asks to place/modify/cancel."
    )


def _parse_request_token(raw: str) -> tuple[str | None, str | None]:
    """Return (request_token, failure_message). failure_message set on login status=failure."""
    text = (raw or "").strip()
    if not text:
        return None, None
    if "://" in text or "request_token=" in text:
        parsed = urlparse(text)
        qs = parse_qs(parsed.query)
        status = (qs.get("status") or [""])[0].lower()
        action = (qs.get("action") or [""])[0].lower()
        if action == "login" and status == "failure":
            return None, "error: Kite login failed (action=login&status=failure). Ask the user to try login again."
        token = (qs.get("request_token") or [""])[0].strip()
        if token:
            return token, None
        return None, "error: could not find request_token in the callback URL."
    return text, None


def _normalize_instruments(instruments: Any) -> list[str]:
    """Normalize to a list of instrument keys.

    Split ONLY on commas — never on whitespace — so symbols with spaces
    (e.g. NSE:NIFTY 50, NSE:INDIA VIX) stay intact as a single key.
    Accepts a bare string, a comma-separated string, or a list/tuple.
    """
    if instruments is None:
        return []
    if isinstance(instruments, str):
        text = instruments.strip()
        if not text:
            return []
        return [p.strip() for p in text.split(",") if p.strip()]
    if isinstance(instruments, (list, tuple)):
        out: list[str] = []
        for item in instruments:
            out.extend(_normalize_instruments(item))
        return out
    return [str(instruments)]


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _classify_kite_error(status_code: int, body: dict[str, Any] | str) -> str:
    if isinstance(body, dict):
        err_type = str(body.get("error_type") or "")
        message = str(body.get("message") or body.get("error") or "")
    else:
        err_type = ""
        message = str(body)
    combined = f"{err_type} {message}".lower()

    if (
        status_code == 403
        and ("tokenexception" in combined or "token" in combined and "invalid" in combined)
    ) or err_type == "TokenException":
        return (
            "Your Kite access token is expired or invalid (tokens expire daily around 7:30am IST). "
            "Run action='login', finish the login, then pass the request_token to action='exchange'."
        )

    tier_markers = (
        "permissionexception",
        "tierexception",
        "not allowed",
        "insufficient permission",
        "insufficient permissions",
        "subscription",
        "upgrade",
        "plan does not",
        "only available",
    )
    if status_code == 403 or any(m in combined for m in tier_markers):
        # Prefer specific wording when historical/ws mentioned
        if "historical" in combined or "candle" in combined:
            return (
                "Blocked by your Kite Connect plan: historical candle data requires the paid "
                "Connect tier. The code path is implemented and will work as soon as you "
                "upgrade — no rebuild needed."
            )
        if "websocket" in combined or "ticker" in combined or "stream" in combined:
            return (
                "Blocked by your Kite Connect plan: live WebSocket tick streaming requires the "
                "paid Connect tier. The code path is implemented and will work as soon as you "
                "upgrade — no rebuild needed."
            )
        return (
            f"Blocked by your Kite Connect plan: {message or err_type or 'permission denied'}. "
            "The code path is implemented and will work as soon as you upgrade — no rebuild needed."
        )

    if isinstance(body, dict):
        return f"error: Kite API {status_code} {err_type}: {message}".strip()
    return f"error: Kite API {status_code}: {message}"


def _api(
    method: str,
    path: str,
    *,
    api_key: str,
    access_token: str | None = None,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    json_body: Any = None,
    auth: bool = True,
) -> Any:
    url = path if path.startswith("http") else f"{_API_BASE}{path}"
    headers: dict[str, str] = {"X-Kite-Version": "3"}
    if auth and access_token:
        headers["Authorization"] = f"token {api_key}:{access_token}"

    kwargs: dict[str, Any] = {"headers": headers, "timeout": _TIMEOUT, "params": params}
    if json_body is not None:
        kwargs["json"] = json_body
        headers["Content-Type"] = "application/json"
    elif data is not None:
        kwargs["data"] = data

    try:
        resp = requests.request(method.upper(), url, **kwargs)
    except requests.RequestException as exc:
        raise RuntimeError(f"error: Kite request failed: {exc}") from exc

    text = resp.text or ""
    try:
        parsed: Any = resp.json() if text.strip() else {}
    except ValueError:
        parsed = text

    if resp.status_code >= 400:
        raise RuntimeError(_classify_kite_error(resp.status_code, parsed if isinstance(parsed, dict) else text))

    if isinstance(parsed, dict) and parsed.get("status") == "error":
        raise RuntimeError(_classify_kite_error(resp.status_code, parsed))

    if isinstance(parsed, dict) and "data" in parsed:
        return parsed["data"]
    return parsed


def _authed(account_name: str) -> tuple[dict[str, Any], str] | str:
    creds = _load_credentials(account_name)
    if isinstance(creds, str):
        return creds
    tok = _load_token(creds["account_name"])
    if not tok or not tok.get("access_token"):
        return (
            "error: no access token cached. Run action='login', finish login in the browser, "
            "then action='exchange' with the request_token (or full callback URL)."
        )
    return creds, str(tok["access_token"])


# ---------------------------------------------------------------------------
# Order validation / payload
# ---------------------------------------------------------------------------


def _build_order_payload(
    *,
    exchange: str,
    tradingsymbol: str,
    transaction_type: str,
    quantity: Any,
    product: str = "CNC",
    order_type: str = "MARKET",
    validity: str = "DAY",
    price: Any = None,
    trigger_price: Any = None,
    disclosed_quantity: Any = None,
    validity_ttl: Any = None,
    iceberg_legs: Any = None,
    iceberg_quantity: Any = None,
    tag: str | None = None,
) -> dict[str, Any] | str:
    exch = (exchange or "").strip().upper()
    symbol = (tradingsymbol or "").strip().upper()
    txn = (transaction_type or "").strip().upper()
    prod = (product or "CNC").strip().upper()
    otype = (order_type or "MARKET").strip().upper()
    val = (validity or "DAY").strip().upper()

    if not exch:
        return "error: exchange is required (e.g. NSE, BSE, NFO)."
    if not symbol:
        return "error: tradingsymbol is required (e.g. INFY)."
    if txn not in _TXN:
        return f"error: transaction_type must be BUY or SELL, got {transaction_type!r}."
    if prod not in _PRODUCTS:
        return f"error: product must be one of {sorted(_PRODUCTS)}, got {product!r}."
    if otype not in _ORDER_TYPES:
        return f"error: order_type must be one of {sorted(_ORDER_TYPES)}, got {order_type!r}."
    if val not in _VALIDITY:
        return f"error: validity must be one of {sorted(_VALIDITY)}, got {validity!r}."

    try:
        qty = int(quantity)
    except (TypeError, ValueError):
        return f"error: quantity must be a positive integer, got {quantity!r}."
    if qty <= 0:
        return "error: quantity must be a positive integer."

    if tag is not None and str(tag) and len(str(tag)) > 20:
        return "error: tag must be <= 20 characters."

    if otype == "MARKET" and price not in (None, "", 0, 0.0, "0"):
        return "error: MARKET orders must not carry a price."
    if otype == "LIMIT" and price in (None, ""):
        return "error: LIMIT orders require price."
    if otype in {"SL", "SL-M"} and trigger_price in (None, ""):
        return f"error: {otype} orders require trigger_price."
    if otype == "SL" and price in (None, ""):
        return "error: SL orders require both price and trigger_price."

    payload: dict[str, Any] = {
        "exchange": exch,
        "tradingsymbol": symbol,
        "transaction_type": txn,
        "quantity": qty,
        "product": prod,
        "order_type": otype,
        "validity": val,
    }
    if otype != "MARKET" and price not in (None, ""):
        payload["price"] = float(price)
    if trigger_price not in (None, ""):
        payload["trigger_price"] = float(trigger_price)
    if disclosed_quantity not in (None, ""):
        payload["disclosed_quantity"] = int(disclosed_quantity)
    if val == "TTL" and validity_ttl not in (None, ""):
        payload["validity_ttl"] = int(validity_ttl)
    if iceberg_legs not in (None, ""):
        payload["iceberg_legs"] = int(iceberg_legs)
    if iceberg_quantity not in (None, ""):
        payload["iceberg_quantity"] = int(iceberg_quantity)
    if tag:
        payload["tag"] = str(tag)[:20]
    return payload


# ---------------------------------------------------------------------------
# Instruments cache
# ---------------------------------------------------------------------------


def _fetch_instruments_csv(
    api_key: str, access_token: str, exchange: str | None = None
) -> str:
    path = f"/instruments/{exchange}" if exchange else "/instruments"
    url = f"{_API_BASE}{path}"
    headers = {
        "X-Kite-Version": "3",
        "Authorization": f"token {api_key}:{access_token}",
    }
    resp = requests.get(url, headers=headers, timeout=120)
    if resp.status_code >= 400:
        try:
            parsed = resp.json()
        except ValueError:
            parsed = resp.text
        raise RuntimeError(_classify_kite_error(resp.status_code, parsed if isinstance(parsed, dict) else resp.text))
    return resp.text


def _ensure_instruments(
    api_key: str,
    access_token: str,
    *,
    refresh: bool = False,
    exchange: str | None = None,
) -> Path:
    _ensure_aanya_dir()
    cache = _INSTRUMENTS_CACHE
    if exchange:
        cache = _AANYA_DIR / f"zerodha_instruments_{exchange.upper()}.csv"
    if refresh or not cache.is_file() or cache.stat().st_size == 0:
        text = _fetch_instruments_csv(api_key, access_token, exchange)
        cache.write_text(text, encoding="utf-8")
        _chmod600(cache)
    return cache


def _search_instruments(
    cache: Path,
    search: str = "",
    limit: int = 25,
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    needle = (search or "").strip().upper()
    with cache.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if needle:
                blob = " ".join(
                    str(row.get(k) or "")
                    for k in (
                        "tradingsymbol",
                        "name",
                        "exchange",
                        "instrument_type",
                        "expiry",
                    )
                ).upper()
                exch_sym = f"{row.get('exchange', '')}:{row.get('tradingsymbol', '')}".upper()
                if needle not in blob and needle not in exch_sym and not exch_sym.endswith(":" + needle):
                    # also match bare symbol
                    if row.get("tradingsymbol", "").upper() != needle and f"{row.get('exchange')}:{row.get('tradingsymbol')}".upper() != needle:
                        continue
            rows.append(dict(row))
            if len(rows) >= max(1, int(limit or 25)):
                break
    return rows


def _exact_instrument_matches(
    cache: Path, exchange: str, key: str
) -> list[dict[str, str]]:
    """Full-dump exact match on exchange + tradingsymbol, else exchange + name.

    No fuzzy matching and no row limit — indices (segment INDICES / type IDX)
    are included the same as equities. Same display name on two exchanges only
    matches when ``exchange`` is set (or both are returned for the caller to
    disambiguate).
    """
    key_u = (key or "").strip().upper()
    exch_u = (exchange or "").strip().upper()
    if not key_u:
        return []
    by_ts: list[dict[str, str]] = []
    by_name: list[dict[str, str]] = []
    with cache.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            row_exch = (row.get("exchange") or "").strip().upper()
            if exch_u and row_exch != exch_u:
                continue
            row_ts = (row.get("tradingsymbol") or "").strip().upper()
            row_name = (row.get("name") or "").strip().upper()
            if row_ts == key_u:
                by_ts.append(dict(row))
            elif row_name == key_u:
                by_name.append(dict(row))
    # Prefer exact tradingsymbol hits over name-only hits
    return by_ts or by_name


def _resolve_symbol_row(
    api_key: str, access_token: str, symbol: str
) -> dict[str, str] | str:
    raw = (symbol or "").strip()
    if not raw:
        return "error: symbol is required."
    exchange = ""
    tradingsymbol = raw.upper()
    if ":" in raw:
        exchange, tradingsymbol = raw.split(":", 1)
        exchange = exchange.strip().upper()
        tradingsymbol = tradingsymbol.strip().upper()

    cache = _ensure_instruments(api_key, access_token, exchange=exchange or None)
    exact = _exact_instrument_matches(cache, exchange, tradingsymbol)
    if not exact:
        # refresh once in case the cache is stale / missing the symbol
        cache = _ensure_instruments(api_key, access_token, refresh=True, exchange=exchange or None)
        exact = _exact_instrument_matches(cache, exchange, tradingsymbol)
    if not exact:
        return f"error: instrument not found: {symbol}"
    if not exchange:
        exchanges = sorted({(r.get("exchange") or "").upper() for r in exact if r.get("exchange")})
        if len(exchanges) > 1:
            return (
                f"error: ambiguous instrument {symbol!r} — exists on "
                f"{', '.join(exchanges)}; use EXCHANGE:SYMBOL (e.g. NSE:{tradingsymbol})"
            )
    # Prefer tradingsymbol exact already applied; among remaining, prefer
    # cash/index rows (EQ / IDX / INDICES segment) over FUT/CE/PE, then token.
    def _rank(r: dict[str, str]) -> tuple:
        itype = (r.get("instrument_type") or "").upper()
        segment = (r.get("segment") or "").upper()
        is_cash_or_index = itype in {"EQ", "IDX"} or segment == "INDICES" or segment.endswith("-INDEX")
        return (0 if is_cash_or_index else 1, r.get("instrument_token") or "")

    exact.sort(key=_rank)
    return exact[0]


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------


def _append_webhook_log(entry: dict[str, Any]) -> None:
    _ensure_aanya_dir()
    line = json.dumps({"ts": datetime.now(_IST).isoformat(), **entry}, default=str)
    with _WEBHOOK_LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


class _WebhookHandler(BaseHTTPRequestHandler):
    server_version = "AanyaZerodhaWebhook/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return  # quiet

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _send(self, code: int, body: str, content_type: str = "application/json") -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/", "/health"):
            self._send(200, _ok({"status": "ok", "service": "zerodha_webhook"}))
            return
        self._send(404, _ok({"error": "not found"}))

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        body = self._read_body()
        cfg = getattr(self.server, "zerodha_cfg", {})  # type: ignore[attr-defined]

        if parsed.path.rstrip("/") == "/kite/postback":
            self._handle_postback(body, cfg)
            return

        m = re.match(r"^/kite/tv/([^/]+)/?$", parsed.path)
        if m:
            self._handle_tv(m.group(1), body, cfg)
            return

        self._send(404, _ok({"error": "not found"}))

    def _handle_postback(self, body: bytes, cfg: dict[str, Any]) -> None:
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype:
            try:
                form = json.loads(body.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                form = {}
        else:
            form = {k: (v[0] if isinstance(v, list) else v) for k, v in parse_qs(body.decode("utf-8")).items()}

        order_id = str(form.get("order_id") or "")
        order_timestamp = str(form.get("order_timestamp") or "")
        checksum = str(form.get("checksum") or "")
        api_secret = str(cfg.get("api_secret") or "")
        expected = hashlib.sha256(f"{order_id}{order_timestamp}{api_secret}".encode("utf-8")).hexdigest()
        verified = bool(checksum) and checksum == expected
        entry = {
            "kind": "kite_postback",
            "verified": verified,
            "checksum_status": "VERIFIED" if verified else "CHECKSUM MISMATCH",
            "order_id": order_id,
            "order_timestamp": order_timestamp,
            "payload": form,
        }
        _append_webhook_log(entry)
        self._send(200, _ok({"ok": True, "checksum_status": entry["checksum_status"]}))

    def _handle_tv(self, secret: str, body: bytes, cfg: dict[str, Any]) -> None:
        expected_secret = str(cfg.get("secret") or "")
        if not expected_secret or secret != expected_secret:
            _append_webhook_log(
                {
                    "kind": "tv_alert",
                    "accepted": False,
                    "reason": "wrong_or_missing_secret",
                    "path_secret_len": len(secret),
                }
            )
            self._send(403, _ok({"error": "forbidden: wrong or missing secret"}))
            return

        text = body.decode("utf-8", errors="replace").strip()
        order_spec: dict[str, Any] | None = None
        try:
            parsed_json = json.loads(text) if text.startswith("{") else None
        except json.JSONDecodeError:
            parsed_json = None

        if isinstance(parsed_json, dict):
            order_spec = _tv_json_to_order(parsed_json)
        else:
            order_spec = _tv_text_to_order(text)

        if isinstance(order_spec, str):
            _append_webhook_log({"kind": "tv_alert", "accepted": False, "reason": order_spec, "raw": text})
            self._send(400, _ok({"error": order_spec}))
            return

        allow_live = bool(cfg.get("allow_live_orders"))
        account = str(cfg.get("account_name") or _DEFAULT_ACCOUNT)
        if not allow_live:
            msg = f"dry-run: would have placed {order_spec}"
            _append_webhook_log(
                {
                    "kind": "tv_alert",
                    "accepted": True,
                    "dry_run": True,
                    "order": order_spec,
                    "raw": text,
                }
            )
            self._send(200, _ok({"ok": True, "result": msg}))
            return

        # Live placement — still goes through confirm path internally
        result = _zerodha_integration(
            action="place_order",
            account_name=account,
            confirm=True,
            **order_spec,
        )
        _append_webhook_log(
            {
                "kind": "tv_alert",
                "accepted": True,
                "dry_run": False,
                "order": order_spec,
                "result": result,
                "raw": text,
            }
        )
        self._send(200, _ok({"ok": True, "result": result}))


def _tv_text_to_order(text: str) -> dict[str, Any] | str:
    # e.g. "BUY INFY 10" or "SELL NSE:SBIN 5 LIMIT 1500"
    parts = text.strip().split()
    if len(parts) < 3:
        return "error: expected text like 'BUY INFY 10'"
    side = parts[0].upper()
    if side not in _TXN:
        return f"error: side must be BUY/SELL, got {parts[0]!r}"
    symbol = parts[1]
    exchange = "NSE"
    tradingsymbol = symbol
    if ":" in symbol:
        exchange, tradingsymbol = symbol.split(":", 1)
    try:
        qty = int(parts[2])
    except ValueError:
        return f"error: quantity must be int, got {parts[2]!r}"
    order_type = "MARKET"
    price = None
    if len(parts) >= 4:
        order_type = parts[3].upper()
    if len(parts) >= 5:
        try:
            price = float(parts[4])
        except ValueError:
            return f"error: bad price {parts[4]!r}"
    return {
        "exchange": exchange.upper(),
        "tradingsymbol": tradingsymbol.upper(),
        "transaction_type": side,
        "quantity": qty,
        "product": "CNC",
        "order_type": order_type,
        "price": price,
        "variety": "regular",
    }


def _tv_json_to_order(data: dict[str, Any]) -> dict[str, Any] | str:
    symbol = str(data.get("symbol") or data.get("tradingsymbol") or "").strip()
    if not symbol:
        return "error: JSON alert missing symbol/tradingsymbol"
    exchange = str(data.get("exchange") or "NSE").upper()
    tradingsymbol = symbol
    if ":" in symbol:
        exchange, tradingsymbol = symbol.split(":", 1)
    side = str(data.get("action") or data.get("side") or data.get("transaction_type") or "").upper()
    if side not in _TXN:
        return "error: JSON alert missing BUY/SELL action/side"
    qty = data.get("qty") if data.get("qty") is not None else data.get("quantity")
    return {
        "exchange": exchange,
        "tradingsymbol": tradingsymbol.upper(),
        "transaction_type": side,
        "quantity": qty,
        "product": str(data.get("product") or "CNC").upper(),
        "order_type": str(data.get("order_type") or "MARKET").upper(),
        "price": data.get("price"),
        "trigger_price": data.get("trigger_price"),
        "variety": str(data.get("variety") or "regular"),
    }


def _webhook_start(
    *,
    port: int,
    secret: str,
    allow_live_orders: bool,
    account_name: str,
) -> str:
    global _webhook_server, _webhook_thread, _webhook_cfg
    creds = _load_credentials(account_name)
    if isinstance(creds, str):
        return creds

    with _webhook_lock:
        if _webhook_server is not None:
            return _ok(
                {
                    "already_running": True,
                    **_webhook_public_status(),
                }
            )
        cfg = {
            "port": int(port),
            "secret": secret or "aanya-tv-secret",
            "allow_live_orders": bool(allow_live_orders),
            "account_name": creds["account_name"],
            "api_secret": creds["api_secret"],
            "api_key": creds["api_key"],
        }
        try:
            server = ThreadingHTTPServer(("0.0.0.0", int(port)), _WebhookHandler)
        except OSError as exc:
            return f"error: could not bind webhook port {port}: {exc}"
        server.zerodha_cfg = cfg  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True, name="zerodha-webhook")
        thread.start()
        _webhook_server = server
        _webhook_thread = thread
        _webhook_cfg = cfg

    note = (
        "Note: the Zerodha developer portal rejects localhost/127.0.0.1 postback URLs, "
        "so real production postbacks need a public https tunnel (cloudflared/ngrok). "
        "The receiver is fully testable locally today."
    )
    return _ok(
        {
            "started": True,
            "port": int(port),
            "postback_url": f"http://127.0.0.1:{port}/kite/postback",
            "tv_alert_url": f"http://127.0.0.1:{port}/kite/tv/{cfg['secret']}",
            "allow_live_orders": bool(allow_live_orders),
            "account_name": creds["account_name"],
            "note": note,
        }
    )


def _webhook_public_status() -> dict[str, Any]:
    if _webhook_server is None:
        return {"running": False}
    cfg = _webhook_cfg
    port = cfg.get("port", _DEFAULT_WEBHOOK_PORT)
    return {
        "running": True,
        "port": port,
        "postback_url": f"http://127.0.0.1:{port}/kite/postback",
        "tv_alert_url": f"http://127.0.0.1:{port}/kite/tv/{cfg.get('secret', '')}",
        "allow_live_orders": bool(cfg.get("allow_live_orders")),
        "account_name": cfg.get("account_name"),
    }


def _webhook_stop() -> str:
    global _webhook_server, _webhook_thread, _webhook_cfg
    with _webhook_lock:
        if _webhook_server is None:
            return _ok({"stopped": False, "reason": "not running"})
        try:
            _webhook_server.shutdown()
            _webhook_server.server_close()
        except Exception as exc:  # noqa: BLE001
            return f"error: stopping webhook failed: {exc}"
        _webhook_server = None
        _webhook_thread = None
        _webhook_cfg = {}
    return _ok({"stopped": True})


def _webhook_log_tail(limit: int = 50) -> str:
    if not _WEBHOOK_LOG.is_file():
        return _ok({"lines": [], "path": str(_WEBHOOK_LOG)})
    lines = _WEBHOOK_LOG.read_text(encoding="utf-8").splitlines()
    return _ok({"path": str(_WEBHOOK_LOG), "lines": lines[-max(1, int(limit or 50)) :]})


# ---------------------------------------------------------------------------
# WebSocket ticks
# ---------------------------------------------------------------------------


def _stream_ticks(
    *,
    api_key: str,
    access_token: str,
    instruments: list[str],
    mode: str = "ltp",
    duration_seconds: float = 5.0,
    cancel_event: threading.Event | None = None,
) -> str:
    try:
        import websockets  # type: ignore
        import asyncio
    except ImportError:
        return (
            "error: websockets package is not installed. "
            "Install websockets to use stream_ticks, or upgrade and retry."
        )

    # Resolve symbols to instrument tokens when needed
    tokens: list[int] = []
    for item in instruments:
        item = item.strip()
        if item.isdigit():
            tokens.append(int(item))
            continue
        row = _resolve_symbol_row(api_key, access_token, item)
        if isinstance(row, str):
            return row
        tokens.append(int(row["instrument_token"]))

    if not tokens:
        return "error: instruments required for stream_ticks (e.g. NSE:INFY or instrument tokens)."

    mode = (mode or "ltp").lower()
    if mode not in {"ltp", "quote", "full"}:
        return "error: mode must be ltp, quote, or full."

    url = f"{_WS_URL}?api_key={urllib.parse.quote(api_key)}&access_token={urllib.parse.quote(access_token)}"
    collected: list[dict[str, Any]] = []
    error_holder: list[str] = []

    async def _run() -> None:
        try:
            async with websockets.connect(url, open_timeout=15, close_timeout=5) as ws:
                # Binary subscribe: first send JSON subscribe (Kite accepts JSON text too)
                await ws.send(
                    json.dumps({"a": "subscribe", "v": tokens})
                )
                await ws.send(json.dumps({"a": "mode", "v": [mode, tokens]}))
                deadline = time.monotonic() + max(1.0, float(duration_seconds))
                while time.monotonic() < deadline:
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    if isinstance(msg, bytes):
                        collected.append(_parse_kite_binary(msg))
                    else:
                        collected.append({"raw_text": str(msg)[:500]})
                    if len(collected) >= 50:
                        break
        except Exception as exc:  # noqa: BLE001
            error_holder.append(str(exc))

    try:
        asyncio.run(_run())
    except Exception as exc:  # noqa: BLE001
        return _tier_or_error(str(exc), "WebSocket tick streaming")

    if cancel_event is not None and cancel_event.is_set():
        return "(cancelled)"

    if error_holder and not collected:
        return _tier_or_error(error_holder[0], "WebSocket tick streaming")

    return _ok(
        {
            "instruments": instruments,
            "tokens": tokens,
            "mode": mode,
            "duration_seconds": duration_seconds,
            "ticks": collected,
            "tick_count": len(collected),
            "errors": error_holder,
        }
    )


def _tier_or_error(message: str, feature: str) -> str:
    low = message.lower()
    if any(
        m in low
        for m in (
            "permission",
            "not allowed",
            "403",
            "insufficient",
            "subscription",
            "tier",
        )
    ):
        return (
            f"Blocked by your Kite Connect plan: {feature} requires the paid Connect tier. "
            "The code path is implemented and will work as soon as you upgrade — no rebuild needed. "
            f"Detail: {message}"
        )
    if "token" in low and ("invalid" in low or "expired" in low):
        return (
            "Your Kite access token is expired or invalid (tokens expire daily around 7:30am IST). "
            "Run action='login', finish the login, then pass the request_token to action='exchange'."
        )
    return f"error: {message}"


def _parse_kite_binary(payload: bytes) -> dict[str, Any]:
    """Best-effort parse of Kite binary tick packets into a summary dict."""
    if len(payload) < 2:
        return {"raw_len": len(payload)}
    # Packet count is first 2 bytes big-endian for multi-packet
    try:
        import struct

        n = struct.unpack(">H", payload[0:2])[0]
        offset = 2
        ticks = []
        for _ in range(min(n, 20)):
            if offset + 4 > len(payload):
                break
            length = struct.unpack(">H", payload[offset : offset + 2])[0]
            offset += 2
            chunk = payload[offset : offset + length]
            offset += length
            if len(chunk) >= 8:
                token = struct.unpack(">I", chunk[0:4])[0]
                ltp = struct.unpack(">I", chunk[4:8])[0] / 100.0
                ticks.append({"instrument_token": token, "ltp": ltp, "packet_len": length})
            else:
                ticks.append({"packet_len": length, "raw_hex": chunk.hex()[:64]})
        return {"packet_count": n, "ticks": ticks}
    except Exception:  # noqa: BLE001
        return {"raw_len": len(payload), "raw_hex": payload[:32].hex()}


# ---------------------------------------------------------------------------
# Capabilities probe
# ---------------------------------------------------------------------------


def _capabilities(account_name: str) -> str:
    rows: list[dict[str, str]] = []
    creds = _load_credentials(account_name)
    if isinstance(creds, str):
        return _ok(
            {
                "account_name": account_name,
                "probe": [
                    {"check": "credentials", "status": "FAIL", "detail": creds},
                    {"check": "instruments", "status": "SKIP", "detail": "no credentials"},
                    {"check": "quote", "status": "SKIP", "detail": "no credentials"},
                    {"check": "historical", "status": "SKIP", "detail": "no credentials"},
                    {"check": "websocket", "status": "SKIP", "detail": "no credentials"},
                ],
            }
        )

    tok = _load_token(creds["account_name"])
    access = (tok or {}).get("access_token")
    if not access:
        rows.append({"check": "credentials", "status": "OK", "detail": "api_key present, no access token"})
        for name in ("instruments", "quote", "historical", "websocket"):
            rows.append({"check": name, "status": "SKIP", "detail": "no access token"})
        return _ok({"account_name": creds["account_name"], "probe": rows})

    rows.append({"check": "credentials", "status": "OK", "detail": "api_key + access_token present"})

    # instruments
    try:
        _ensure_instruments(creds["api_key"], str(access), refresh=False)
        rows.append({"check": "instruments", "status": "OK", "detail": "instrument dump readable"})
    except Exception as exc:  # noqa: BLE001
        rows.append({"check": "instruments", "status": "FAIL", "detail": str(exc)})

    # quote
    try:
        _api(
            "GET",
            "/quote/ltp",
            api_key=creds["api_key"],
            access_token=str(access),
            params=[("i", "NSE:INFY")],
        )
        rows.append({"check": "quote", "status": "OK", "detail": "LTP for NSE:INFY ok"})
    except Exception as exc:  # noqa: BLE001
        rows.append({"check": "quote", "status": "FAIL", "detail": str(exc)})

    # historical — NIFTY 50 token is commonly 256265
    try:
        today = datetime.now(_IST).date()
        frm = (today - timedelta(days=5)).isoformat()
        to = today.isoformat()
        _api(
            "GET",
            "/instruments/historical/256265/day",
            api_key=creds["api_key"],
            access_token=str(access),
            params={"from": frm, "to": to},
        )
        rows.append({"check": "historical", "status": "OK", "detail": "day candles for token 256265 ok"})
    except Exception as exc:  # noqa: BLE001
        rows.append({"check": "historical", "status": "FAIL", "detail": str(exc)})

    # websocket brief attempt
    try:
        result = _stream_ticks(
            api_key=creds["api_key"],
            access_token=str(access),
            instruments=["256265"],
            mode="ltp",
            duration_seconds=2.0,
        )
        if result.startswith("Blocked by your Kite Connect plan"):
            rows.append({"check": "websocket", "status": "BLOCKED", "detail": result})
        elif result.startswith("error:") or result.startswith("Your Kite access token"):
            rows.append({"check": "websocket", "status": "FAIL", "detail": result})
        else:
            rows.append({"check": "websocket", "status": "OK", "detail": "received stream response"})
    except Exception as exc:  # noqa: BLE001
        rows.append({"check": "websocket", "status": "FAIL", "detail": str(exc)})

    return _ok({"account_name": creds["account_name"], "probe": rows})


# ---------------------------------------------------------------------------
# Main handler
# ---------------------------------------------------------------------------


def _zerodha_integration(
    action: str = "",
    account_name: str = _DEFAULT_ACCOUNT,
    confirm: bool = False,
    request_token: str = "",
    callback_url: str = "",
    exchange: str = "",
    tradingsymbol: str = "",
    transaction_type: str = "",
    quantity: Any = None,
    product: str = "CNC",
    order_type: str = "MARKET",
    validity: str = "DAY",
    price: Any = None,
    trigger_price: Any = None,
    disclosed_quantity: Any = None,
    validity_ttl: Any = None,
    iceberg_legs: Any = None,
    iceberg_quantity: Any = None,
    tag: str = "",
    variety: str = "regular",
    order_id: str = "",
    parent_order_id: str = "",
    trigger_id: Any = None,
    trigger_type: str = "",
    trigger_values: Any = None,
    last_price: Any = None,
    orders: Any = None,
    instruments: Any = None,
    instrument_token: Any = None,
    symbol: str = "",
    search: str = "",
    limit: Any = 25,
    refresh: bool = False,
    interval: str = "day",
    from_date: str = "",
    to_date: str = "",
    continuous: bool = False,
    oi: bool = False,
    mode: str = "ltp",
    duration_seconds: Any = 5,
    segment: str = "",
    position_exchange: str = "",
    position_tradingsymbol: str = "",
    old_product: str = "",
    new_product: str = "",
    position_type: str = "day",
    quantity_to_convert: Any = None,
    sip_id: str = "",
    mf_isin: str = "",
    amount: Any = None,
    frequency: str = "",
    port: Any = _DEFAULT_WEBHOOK_PORT,
    secret: str = "",
    allow_live_orders: bool = False,
    log_limit: Any = 50,
    order_margin_orders: Any = None,
    cancel_event: threading.Event | None = None,
    **_extra: Any,
) -> str:
    try:
        act = (action or "").strip().lower()
        if not act or act not in _VALID_ACTIONS:
            unknown = f"error: unknown or missing action {action!r}.\n\n" if action else ""
            return unknown + _action_list()

        account = (account_name or _DEFAULT_ACCOUNT).strip() or _DEFAULT_ACCOUNT

        # --- inventory / meta (no token needed) ---
        if act == "list_accounts":
            accounts = _discover_accounts()
            return _ok({"accounts": accounts, "count": len(accounts)})

        if act == "capabilities":
            return _capabilities(account)

        if act in ("webhook_status",):
            return _ok(_webhook_public_status())

        if act == "webhook_stop":
            return _webhook_stop()

        if act == "webhook_log":
            return _webhook_log_tail(int(log_limit or 50))

        if act == "webhook_start":
            return _webhook_start(
                port=int(port or _DEFAULT_WEBHOOK_PORT),
                secret=str(secret or "aanya-tv-secret"),
                allow_live_orders=bool(allow_live_orders),
                account_name=account,
            )

        # Credentials for everything else
        creds = _load_credentials(account)
        if isinstance(creds, str):
            return creds
        account = creds["account_name"]
        api_key = creds["api_key"]
        api_secret = creds["api_secret"]

        # --- auth (partially token-free) ---
        if act == "login_url":
            url = f"{_LOGIN_BASE}?api_key={urllib.parse.quote(api_key)}&v=3"
            return _ok(
                {
                    "login_url": url,
                    "api_key": api_key,
                    "api_secret_masked": _mask_secret(api_secret),
                    "redirect_url": creds.get("redirect_url"),
                    "account_name": account,
                    "instruction": "Open the URL, log in, then pass the redirect callback URL (or request_token) to action='exchange'.",
                }
            )

        if act == "login":
            url = f"{_LOGIN_BASE}?api_key={urllib.parse.quote(api_key)}&v=3"
            opened = False
            open_error = ""
            try:
                subprocess.Popen(  # noqa: S603
                    ["open", "-a", "Google Chrome", url],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                opened = True
            except Exception as exc:  # noqa: BLE001
                open_error = str(exc)
            return _ok(
                {
                    "login_url": url,
                    "opened_in_chrome": opened,
                    "open_error": open_error or None,
                    "api_key": api_key,
                    "api_secret_masked": _mask_secret(api_secret),
                    "redirect_url": creds.get("redirect_url"),
                    "account_name": account,
                    "instruction": (
                        "Finish login in the browser window, then paste the full redirect URL "
                        "(e.g. http://127.0.0.1:8765/callback?request_token=...&action=login&status=success) "
                        "back via action='exchange'."
                    ),
                }
            )

        if act == "exchange":
            raw = (request_token or callback_url or "").strip()
            token, fail = _parse_request_token(raw)
            if fail:
                return fail
            if not token:
                return "error: request_token (or full callback URL) is required for exchange."
            cs = _checksum(api_key, token, api_secret)
            data = _api(
                "POST",
                "/session/token",
                api_key=api_key,
                access_token=None,
                data={
                    "api_key": api_key,
                    "request_token": token,
                    "checksum": cs,
                },
                auth=False,
            )
            access = data.get("access_token") if isinstance(data, dict) else None
            user_id = data.get("user_id") if isinstance(data, dict) else None
            if not access:
                return f"error: exchange succeeded but no access_token in response: {data}"
            _save_token(
                account,
                {
                    "access_token": access,
                    "api_key": api_key,
                    "user_id": user_id,
                    "login_time": datetime.now(_IST).isoformat(),
                    "raw_user": {
                        k: data.get(k)
                        for k in ("user_name", "user_shortname", "email", "broker", "user_type")
                        if isinstance(data, dict) and k in data
                    },
                },
            )
            return _ok(
                {
                    "exchanged": True,
                    "user_id": user_id,
                    "login_time": datetime.now(_IST).isoformat(),
                    "token_path": str(_token_path(account)),
                    "account_name": account,
                    "note": "Access token cached. Tokens expire daily around 7:30am IST.",
                }
            )

        if act == "login_status":
            tok = _load_token(account)
            return _ok(
                {
                    "account_name": account,
                    "has_credentials": True,
                    "api_key": api_key,
                    "api_secret_masked": _mask_secret(api_secret),
                    "has_access_token": bool(tok and tok.get("access_token")),
                    "user_id": (tok or {}).get("user_id"),
                    "login_time": (tok or {}).get("login_time"),
                    "token_path": str(_token_path(account)),
                }
            )

        # Remaining actions need an access token (logout can still try)
        if act == "logout":
            tok = _load_token(account)
            access = (tok or {}).get("access_token")
            if access:
                try:
                    _api(
                        "DELETE",
                        "/session/token",
                        api_key=api_key,
                        access_token=None,
                        params={"api_key": api_key, "access_token": access},
                        auth=False,
                    )
                except Exception as exc:  # noqa: BLE001
                    # Still clear local cache
                    _clear_token(account)
                    return _ok({"logged_out": True, "local_cache_cleared": True, "remote_note": str(exc)})
            _clear_token(account)
            return _ok({"logged_out": True, "local_cache_cleared": True})

        auth = _authed(account)
        if isinstance(auth, str):
            return auth
        creds, access_token = auth
        api_key = creds["api_key"]

        if act in _WRITE_ACTIONS:
            refused = _require_confirm(confirm)
            if refused:
                return refused

        # --- profile / portfolio / orders ---
        if act == "profile":
            return _ok(_api("GET", "/user/profile", api_key=api_key, access_token=access_token))

        if act in ("margins", "funds"):
            path = f"/user/margins/{segment}" if segment else "/user/margins"
            return _ok(_api("GET", path, api_key=api_key, access_token=access_token))

        if act == "holdings":
            data = _api("GET", "/portfolio/holdings", api_key=api_key, access_token=access_token)
            # Summarise P&L when present
            summary = []
            if isinstance(data, list):
                for h in data:
                    summary.append(
                        {
                            "tradingsymbol": h.get("tradingsymbol"),
                            "exchange": h.get("exchange"),
                            "quantity": h.get("quantity"),
                            "average_price": h.get("average_price"),
                            "last_price": h.get("last_price"),
                            "pnl": h.get("pnl"),
                            "day_change": h.get("day_change"),
                            "day_change_percentage": h.get("day_change_percentage"),
                        }
                    )
            return _ok({"holdings": data, "pnl_summary": summary})

        if act == "positions":
            return _ok(_api("GET", "/portfolio/positions", api_key=api_key, access_token=access_token))

        if act == "orders":
            return _ok(_api("GET", "/orders", api_key=api_key, access_token=access_token))

        if act == "order_history":
            if not order_id:
                return "error: order_id is required for order_history."
            return _ok(_api("GET", f"/orders/{order_id}", api_key=api_key, access_token=access_token))

        if act == "trades":
            return _ok(_api("GET", "/trades", api_key=api_key, access_token=access_token))

        if act == "order_trades":
            if not order_id:
                return "error: order_id is required for order_trades."
            return _ok(
                _api("GET", f"/orders/{order_id}/trades", api_key=api_key, access_token=access_token)
            )

        if act == "order_margins":
            body = order_margin_orders if order_margin_orders is not None else orders
            if body is None:
                # build from single order fields if provided
                payload = _build_order_payload(
                    exchange=exchange,
                    tradingsymbol=tradingsymbol,
                    transaction_type=transaction_type or "BUY",
                    quantity=quantity or 1,
                    product=product,
                    order_type=order_type,
                    validity=validity,
                    price=price,
                    trigger_price=trigger_price,
                )
                if isinstance(payload, str):
                    return payload
                body = [payload]
            if not isinstance(body, list):
                return "error: order_margins expects a JSON array of order objects (orders=...)."
            return _ok(
                _api(
                    "POST",
                    "/margins/orders",
                    api_key=api_key,
                    access_token=access_token,
                    json_body=body,
                )
            )

        if act == "basket_margins":
            body = orders if orders is not None else order_margin_orders
            if not isinstance(body, list):
                return "error: basket_margins expects orders as a JSON array."
            return _ok(
                _api(
                    "POST",
                    "/margins/basket",
                    api_key=api_key,
                    access_token=access_token,
                    json_body=body,
                )
            )

        if act in ("gtt_list", "gtts"):
            return _ok(_api("GET", "/gtt/triggers", api_key=api_key, access_token=access_token))

        if act == "gtt_get":
            if trigger_id in (None, ""):
                return "error: trigger_id is required for gtt_get."
            return _ok(
                _api("GET", f"/gtt/triggers/{trigger_id}", api_key=api_key, access_token=access_token)
            )

        if act == "auction":
            return _ok(_api("GET", "/portfolio/auction", api_key=api_key, access_token=access_token))

        # --- writes ---
        if act == "place_order":
            # Allow symbol=NSE:INFY shorthand
            exch = exchange
            tsym = tradingsymbol
            if symbol and (not tsym or not exch):
                if ":" in symbol:
                    exch, tsym = symbol.split(":", 1)
                else:
                    tsym = symbol
                    exch = exch or "NSE"
            payload = _build_order_payload(
                exchange=exch,
                tradingsymbol=tsym,
                transaction_type=transaction_type,
                quantity=quantity,
                product=product,
                order_type=order_type,
                validity=validity,
                price=price,
                trigger_price=trigger_price,
                disclosed_quantity=disclosed_quantity,
                validity_ttl=validity_ttl,
                iceberg_legs=iceberg_legs,
                iceberg_quantity=iceberg_quantity,
                tag=tag,
            )
            if isinstance(payload, str):
                return payload
            var = (variety or "regular").strip().lower()
            if var not in _VARIETIES:
                return f"error: variety must be one of {sorted(_VARIETIES)}"
            result = _api(
                "POST",
                f"/orders/{var}",
                api_key=api_key,
                access_token=access_token,
                data=payload,
            )
            return _ok({"placed": True, "variety": var, "order": payload, "result": result})

        if act == "modify_order":
            if not order_id:
                return "error: order_id is required for modify_order."
            var = (variety or "regular").strip().lower()
            data: dict[str, Any] = {}
            for key, val in (
                ("quantity", quantity),
                ("price", price),
                ("order_type", order_type),
                ("validity", validity),
                ("trigger_price", trigger_price),
                ("disclosed_quantity", disclosed_quantity),
                ("parent_order_id", parent_order_id),
            ):
                if val not in (None, ""):
                    data[key] = val
            if not data:
                return "error: modify_order needs at least one field to change."
            result = _api(
                "PUT",
                f"/orders/{var}/{order_id}",
                api_key=api_key,
                access_token=access_token,
                data=data,
            )
            return _ok({"modified": True, "order_id": order_id, "result": result})

        if act == "cancel_order":
            if not order_id:
                return "error: order_id is required for cancel_order."
            var = (variety or "regular").strip().lower()
            params = {}
            if parent_order_id:
                params["parent_order_id"] = parent_order_id
            result = _api(
                "DELETE",
                f"/orders/{var}/{order_id}",
                api_key=api_key,
                access_token=access_token,
                params=params or None,
            )
            return _ok({"cancelled": True, "order_id": order_id, "result": result})

        if act == "exit_position":
            exch = (position_exchange or exchange or "").upper()
            tsym = (position_tradingsymbol or tradingsymbol or "").upper()
            if not exch or not tsym:
                return "error: exit_position needs exchange + tradingsymbol (or position_exchange/position_tradingsymbol)."
            positions = _api("GET", "/portfolio/positions", api_key=api_key, access_token=access_token)
            net = (positions or {}).get("net") if isinstance(positions, dict) else []
            match = None
            for p in net or []:
                if str(p.get("exchange", "")).upper() == exch and str(p.get("tradingsymbol", "")).upper() == tsym:
                    match = p
                    break
            if not match:
                return _ok({"exited": False, "message": f"no open net position for {exch}:{tsym} — nothing to exit."})
            qty = int(match.get("quantity") or 0)
            if qty == 0:
                return _ok({"exited": False, "message": f"{exch}:{tsym} is flat (quantity=0) — nothing to exit."})
            side = "SELL" if qty > 0 else "BUY"
            abs_qty = abs(qty)
            prod = str(match.get("product") or product or "CNC")
            payload = _build_order_payload(
                exchange=exch,
                tradingsymbol=tsym,
                transaction_type=side,
                quantity=abs_qty,
                product=prod,
                order_type="MARKET",
            )
            if isinstance(payload, str):
                return payload
            result = _api(
                "POST",
                "/orders/regular",
                api_key=api_key,
                access_token=access_token,
                data=payload,
            )
            return _ok({"exited": True, "order": payload, "result": result})

        if act == "convert_position":
            exch = (position_exchange or exchange or "").upper()
            tsym = (position_tradingsymbol or tradingsymbol or "").upper()
            if not all([exch, tsym, old_product, new_product]):
                return "error: convert_position needs exchange, tradingsymbol, old_product, new_product."
            qty = quantity_to_convert if quantity_to_convert is not None else quantity
            if qty in (None, ""):
                return "error: convert_position needs quantity (or quantity_to_convert)."
            data = {
                "exchange": exch,
                "tradingsymbol": tsym,
                "transaction_type": (transaction_type or "BUY").upper(),
                "position_type": position_type or "day",
                "quantity": int(qty),
                "old_product": old_product.upper(),
                "new_product": new_product.upper(),
            }
            result = _api(
                "PUT",
                "/portfolio/positions",
                api_key=api_key,
                access_token=access_token,
                data=data,
            )
            return _ok({"converted": True, "result": result})

        if act == "place_gtt":
            ttype = (trigger_type or "single").strip().lower()
            if ttype not in {"single", "two-leg", "oco"}:
                return "error: trigger_type must be single or two-leg (oco)."
            if ttype == "oco":
                ttype = "two-leg"
            exch = (exchange or "NSE").upper()
            tsym = (tradingsymbol or "").upper()
            if not tsym:
                return "error: tradingsymbol required for place_gtt."
            if trigger_values is None:
                return "error: trigger_values required for place_gtt (list of floats)."
            if last_price in (None, ""):
                return "error: last_price required for place_gtt."
            if orders is None:
                return "error: orders required for place_gtt (list of order legs)."
            tv = trigger_values if isinstance(trigger_values, list) else [trigger_values]
            data = {
                "type": ttype,
                "condition": json.dumps(
                    {
                        "exchange": exch,
                        "tradingsymbol": tsym,
                        "trigger_values": [float(x) for x in tv],
                        "last_price": float(last_price),
                    }
                ),
                "orders": json.dumps(orders) if not isinstance(orders, str) else orders,
            }
            result = _api(
                "POST",
                "/gtt/triggers",
                api_key=api_key,
                access_token=access_token,
                data=data,
            )
            return _ok({"placed_gtt": True, "result": result})

        if act == "gtt_delete":
            if trigger_id in (None, ""):
                return "error: trigger_id required for gtt_delete."
            result = _api(
                "DELETE",
                f"/gtt/triggers/{trigger_id}",
                api_key=api_key,
                access_token=access_token,
            )
            return _ok({"deleted": True, "trigger_id": trigger_id, "result": result})

        # --- market data ---
        if act == "instruments":
            exch = (exchange or "").upper() or None
            cache = _ensure_instruments(
                api_key, access_token, refresh=bool(refresh), exchange=exch
            )
            rows = _search_instruments(cache, search=search or symbol or "", limit=int(limit or 25))
            return _ok(
                {
                    "cache": str(cache),
                    "count": len(rows),
                    "instruments": rows,
                }
            )

        if act == "resolve_instrument":
            sym = symbol or tradingsymbol or search
            if exchange and tradingsymbol and ":" not in (sym or ""):
                sym = f"{exchange}:{tradingsymbol}"
            row = _resolve_symbol_row(api_key, access_token, sym or "")
            if isinstance(row, str):
                return row
            return _ok(
                {
                    "instrument_token": int(row.get("instrument_token") or 0),
                    "exchange": row.get("exchange"),
                    "tradingsymbol": row.get("tradingsymbol"),
                    "name": row.get("name"),
                    "expiry": row.get("expiry"),
                    "strike": row.get("strike"),
                    "instrument_type": row.get("instrument_type"),
                    "lot_size": row.get("lot_size"),
                    "tick_size": row.get("tick_size"),
                }
            )

        if act in ("ltp", "quote", "ohlc"):
            inst = _normalize_instruments(instruments or symbol or tradingsymbol)
            if exchange and tradingsymbol and not inst:
                inst = [f"{exchange}:{tradingsymbol}"]
            if not inst:
                return f"error: {act} needs instruments (e.g. NSE:INFY,NSE:SBIN)."
            path = {"ltp": "/quote/ltp", "quote": "/quote", "ohlc": "/quote/ohlc"}[act]
            # requests supports list of tuples for repeated params
            params = [("i", i) for i in inst]
            data = _api("GET", path, api_key=api_key, access_token=access_token, params=params)
            return _ok({"instruments": inst, "data": data})

        if act == "historical":
            token = instrument_token
            if token in (None, "") and (symbol or tradingsymbol):
                sym = symbol or (
                    f"{exchange}:{tradingsymbol}" if exchange and tradingsymbol else tradingsymbol
                )
                row = _resolve_symbol_row(api_key, access_token, sym)
                if isinstance(row, str):
                    return row
                token = row["instrument_token"]
            if token in (None, ""):
                return "error: historical needs instrument_token or symbol."
            iv = (interval or "day").strip()
            if iv not in _INTERVALS:
                return f"error: interval must be one of {sorted(_INTERVALS)}"
            if not from_date or not to_date:
                # default last month
                today = datetime.now(_IST).date()
                to_date = to_date or today.isoformat()
                from_date = from_date or (today - timedelta(days=30)).isoformat()
            params = {
                "from": from_date,
                "to": to_date,
                "continuous": int(bool(continuous)),
                "oi": int(bool(oi)),
            }
            try:
                data = _api(
                    "GET",
                    f"/instruments/historical/{token}/{iv}",
                    api_key=api_key,
                    access_token=access_token,
                    params=params,
                )
            except RuntimeError as exc:
                return str(exc)
            return _ok(
                {
                    "instrument_token": int(token),
                    "interval": iv,
                    "from": from_date,
                    "to": to_date,
                    "candles": data,
                }
            )

        if act == "stream_ticks":
            inst = _normalize_instruments(instruments or symbol or tradingsymbol)
            if not inst:
                return "error: stream_ticks needs instruments (e.g. NSE:INFY)."
            return _stream_ticks(
                api_key=api_key,
                access_token=access_token,
                instruments=inst,
                mode=mode,
                duration_seconds=float(duration_seconds or 5),
                cancel_event=cancel_event,
            )

        # --- mutual funds ---
        if act == "mf_instruments":
            # CSV dump like equity instruments
            url = f"{_API_BASE}/mf/instruments"
            headers = {
                "X-Kite-Version": "3",
                "Authorization": f"token {api_key}:{access_token}",
            }
            resp = requests.get(url, headers=headers, timeout=120)
            if resp.status_code >= 400:
                try:
                    parsed = resp.json()
                except ValueError:
                    parsed = resp.text
                return _classify_kite_error(
                    resp.status_code, parsed if isinstance(parsed, dict) else resp.text
                )
            reader = csv.DictReader(io.StringIO(resp.text))
            rows = []
            needle = (search or "").upper()
            for row in reader:
                if needle and needle not in json.dumps(row).upper():
                    continue
                rows.append(dict(row))
                if len(rows) >= int(limit or 25):
                    break
            return _ok({"count": len(rows), "instruments": rows})

        if act == "mf_orders":
            return _ok(_api("GET", "/mf/orders", api_key=api_key, access_token=access_token))

        if act == "mf_order":
            if not order_id:
                return "error: order_id required for mf_order."
            return _ok(_api("GET", f"/mf/orders/{order_id}", api_key=api_key, access_token=access_token))

        if act == "mf_place_order":
            if not mf_isin and not tradingsymbol:
                return "error: mf_place_order needs mf_isin (or tradingsymbol as ISIN)."
            data = {
                "tradingsymbol": mf_isin or tradingsymbol,
                "transaction_type": (transaction_type or "BUY").upper(),
                "amount": amount if amount is not None else quantity,
            }
            if tag:
                data["tag"] = tag
            result = _api(
                "POST",
                "/mf/orders",
                api_key=api_key,
                access_token=access_token,
                data={k: v for k, v in data.items() if v is not None},
            )
            return _ok({"placed": True, "result": result})

        if act == "mf_cancel_order":
            if not order_id:
                return "error: order_id required for mf_cancel_order."
            result = _api(
                "DELETE",
                f"/mf/orders/{order_id}",
                api_key=api_key,
                access_token=access_token,
            )
            return _ok({"cancelled": True, "result": result})

        if act == "mf_sips":
            return _ok(_api("GET", "/mf/sips", api_key=api_key, access_token=access_token))

        if act == "mf_place_sip":
            if not (mf_isin or tradingsymbol):
                return "error: mf_place_sip needs mf_isin."
            data = {
                "tradingsymbol": mf_isin or tradingsymbol,
                "amount": amount if amount is not None else quantity,
                "instalments": limit if limit not in (None, 25) else -1,
                "frequency": frequency or "monthly",
            }
            result = _api(
                "POST",
                "/mf/sips",
                api_key=api_key,
                access_token=access_token,
                data={k: v for k, v in data.items() if v is not None},
            )
            return _ok({"placed_sip": True, "result": result})

        if act == "mf_cancel_sip":
            if not sip_id:
                return "error: sip_id required for mf_cancel_sip."
            result = _api(
                "DELETE",
                f"/mf/sips/{sip_id}",
                api_key=api_key,
                access_token=access_token,
            )
            return _ok({"cancelled_sip": True, "result": result})

        if act == "mf_holdings":
            return _ok(_api("GET", "/mf/holdings", api_key=api_key, access_token=access_token))

        return _action_list()

    except RuntimeError as exc:
        # Already formatted error strings
        msg = str(exc)
        if msg.startswith(("error:", "refused:", "Your Kite", "Blocked by")):
            return msg
        return f"error: {msg}"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

_ACTION_ENUM = sorted(_VALID_ACTIONS)

register(
    Tool(
        name="zerodha_integration",
        description=(
            "Full Zerodha Kite Connect v3 integration for Harsh's real brokerage account(s). "
            "Covers auth (login URL, request_token→access_token exchange with sha256 checksum, "
            "persistent daily-expiring token cache, profile), account data (funds/margins, "
            "holdings + P&L, net & day positions, order book, order history, trades, order margins, "
            "GTT list), live trading (place/modify/cancel orders across MARKET/LIMIT/SL/SL-M and "
            "CNC/MIS/NRML, variety regular/amo, order tag; exit a position; convert position product "
            "type; place/get/delete GTT single and two-leg OCO), market data (instrument dump + "
            "search/resolve, LTP/quotes/OHLC for one or many instruments across equity/futures/"
            "options/indices, historical candles by token+interval+date range), live WebSocket tick "
            "streaming, mutual funds (MF instruments, MF orders, MF SIPs, MF holdings), and webhooks "
            "(a local postback receiver that validates Kite's checksum, and a TradingView-style alert "
            "receiver that places orders from 'BUY INFY 10' text keyed by a shared-secret URL token). "
            "Use for anything about Harsh's Zerodha trading account, portfolio, positions, orders, "
            "GTTs, market quotes, or Kite Connect API work. Multi-account ready via account_name "
            "(default 'aanya'). Read-only actions are safe; every write action requires explicit confirmation."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": _ACTION_ENUM,
                    "description": "Operation to perform. Call with an unknown/empty action to list all.",
                },
                "account_name": {
                    "type": "string",
                    "description": "Named account (default 'aanya'). Creds from ~/.aanya/zerodha_{name}.json or ZERODHA_{NAME}_* env vars.",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "Required true for every write action (place/modify/cancel order, GTT, MF, exit/convert).",
                },
                "request_token": {
                    "type": "string",
                    "description": "For exchange: raw request_token OR full callback URL containing it.",
                },
                "callback_url": {
                    "type": "string",
                    "description": "Alias for a full Kite redirect URL passed to exchange.",
                },
                "exchange": {"type": "string", "description": "NSE / BSE / NFO / CDS / MCX etc."},
                "tradingsymbol": {"type": "string", "description": "Trading symbol e.g. INFY"},
                "symbol": {
                    "type": "string",
                    "description": "Symbol or EXCHANGE:SYMBOL shorthand for market-data / place_order.",
                },
                "transaction_type": {"type": "string", "description": "BUY or SELL"},
                "quantity": {"type": "integer", "description": "Order quantity (positive integer)"},
                "product": {"type": "string", "description": "CNC / MIS / NRML"},
                "order_type": {"type": "string", "description": "MARKET / LIMIT / SL / SL-M"},
                "validity": {"type": "string", "description": "DAY / IOC / TTL"},
                "price": {"type": "number"},
                "trigger_price": {"type": "number"},
                "disclosed_quantity": {"type": "integer"},
                "validity_ttl": {"type": "integer"},
                "iceberg_legs": {"type": "integer"},
                "iceberg_quantity": {"type": "integer"},
                "tag": {"type": "string", "description": "Order tag (<=20 chars)"},
                "variety": {"type": "string", "description": "regular / amo / co / iceberg"},
                "order_id": {"type": "string"},
                "parent_order_id": {"type": "string"},
                "trigger_id": {"type": "integer", "description": "GTT trigger id"},
                "trigger_type": {"type": "string", "description": "single or two-leg/oco"},
                "trigger_values": {
                    "type": "array",
                    "items": {"type": "number"},
                    "description": "GTT trigger price(s)",
                },
                "last_price": {"type": "number"},
                "orders": {
                    "description": "GTT order legs, or basket/order_margins order array",
                },
                "instruments": {
                    "description": "One instrument or list / comma-separated for ltp/quote/ohlc/stream_ticks",
                },
                "instrument_token": {"type": "integer"},
                "search": {"type": "string", "description": "Search string for instruments"},
                "limit": {"type": "integer"},
                "refresh": {"type": "boolean", "description": "Force refresh instruments cache"},
                "interval": {
                    "type": "string",
                    "description": "Historical interval: minute,3minute,...,day",
                },
                "from_date": {"type": "string", "description": "YYYY-MM-DD"},
                "to_date": {"type": "string", "description": "YYYY-MM-DD"},
                "continuous": {"type": "boolean"},
                "oi": {"type": "boolean"},
                "mode": {"type": "string", "description": "Tick mode: ltp / quote / full"},
                "duration_seconds": {"type": "number", "description": "stream_ticks duration"},
                "segment": {"type": "string", "description": "margins segment e.g. equity"},
                "position_exchange": {"type": "string"},
                "position_tradingsymbol": {"type": "string"},
                "old_product": {"type": "string"},
                "new_product": {"type": "string"},
                "position_type": {"type": "string"},
                "quantity_to_convert": {"type": "integer"},
                "sip_id": {"type": "string"},
                "mf_isin": {"type": "string"},
                "amount": {"type": "number"},
                "frequency": {"type": "string"},
                "port": {"type": "integer", "description": "Webhook listen port (default 8766)"},
                "secret": {"type": "string", "description": "TradingView webhook URL secret"},
                "allow_live_orders": {
                    "type": "boolean",
                    "description": "If true, TV alerts place real orders; otherwise dry-run",
                },
                "log_limit": {"type": "integer"},
                "order_margin_orders": {
                    "description": "Array of order objects for order_margins",
                },
            },
            "required": ["action"],
        },
        handler=_zerodha_integration,
        parallel_safe=False,  # shared token cache + webhook singleton + trading writes
    )
)

"""Convert amounts between currencies using live exchangerate-api.com rates."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from .base import Tool
from .registry import register

_API_URL = "https://api.exchangerate-api.com/v4/latest/{base}"


def _fetch_rates(base: str) -> dict | str:
    url = _API_URL.format(base=base)
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        return f"error: exchange-rate API HTTP {exc.code}: {detail or exc.reason}"
    except urllib.error.URLError as exc:
        return f"error: exchange-rate API request failed: {exc.reason}"
    except Exception as exc:  # noqa: BLE001 — never raise out of a tool handler
        return f"error: exchange-rate API request failed: {exc}"

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return "error: exchange-rate API returned invalid JSON"

    rates = data.get("rates")
    if not isinstance(rates, dict):
        return "error: exchange-rate API response missing rates"
    return rates


def _currency_converter(
    amount: float,
    from_currency: str,
    to_currency: str,
) -> str:
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return f"error: amount must be a number, got {amount!r}"

    if value < 0:
        return "error: amount must be non-negative"

    src = str(from_currency).strip().upper()
    dst = str(to_currency).strip().upper()
    if not src or not dst:
        return "error: from_currency and to_currency are required"

    if len(src) != 3 or not src.isalpha() or len(dst) != 3 or not dst.isalpha():
        return (
            "error: currency codes must be 3-letter ISO codes "
            f"(got from_currency={from_currency!r}, to_currency={to_currency!r})"
        )

    if src == dst:
        return f"{value:g} {src} = {value:g} {dst} (rate: 1)"

    rates = _fetch_rates(src)
    if isinstance(rates, str):
        return rates

    if dst not in rates:
        return f"error: unsupported or unknown target currency: {dst}"

    try:
        rate = float(rates[dst])
    except (TypeError, ValueError):
        return f"error: invalid rate returned for {dst}"

    converted = value * rate
    return (
        f"{value:g} {src} = {converted:.4f} {dst} "
        f"(rate: 1 {src} = {rate} {dst})"
    )


register(
    Tool(
        name="currency_converter",
        description=(
            "Convert between any two currencies using live exchange rates from "
            "exchangerate-api.com. Fetches current rates and performs real-time "
            "conversions."
        ),
        parameters={
            "type": "object",
            "properties": {
                "amount": {
                    "type": "number",
                    "description": "The amount of money to convert.",
                },
                "from_currency": {
                    "type": "string",
                    "description": (
                        "Source currency as a 3-letter ISO code "
                        "(e.g. USD, INR, AED, EUR). For 'dirham' use AED."
                    ),
                },
                "to_currency": {
                    "type": "string",
                    "description": (
                        "Target currency as a 3-letter ISO code "
                        "(e.g. USD, INR, AED, EUR)."
                    ),
                },
            },
            "required": ["amount", "from_currency", "to_currency"],
        },
        handler=_currency_converter,
    )
)

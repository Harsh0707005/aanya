"""Hermetic tests for currency_converter (HTTP mocked; no live network)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from orchestrator.tools.currency_converter import _currency_converter


def _mock_urlopen(payload: dict):
    body = json.dumps(payload).encode("utf-8")
    resp = MagicMock()
    resp.read.return_value = body
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return MagicMock(return_value=resp)


def test_convert_7500_aed_to_inr():
    """Concrete request 1: convert 7500 dirham into indian rupee."""
    rates = {"base": "AED", "rates": {"INR": 22.5, "USD": 0.27, "EUR": 0.25}}
    with patch("urllib.request.urlopen", _mock_urlopen(rates)):
        result = _currency_converter(
            amount=7500, from_currency="AED", to_currency="INR"
        )
    assert not result.startswith("error:")
    assert "7500 AED" in result
    assert "INR" in result
    assert "168750.0000 INR" in result
    assert "rate:" in result


def test_convert_100_usd_to_eur():
    """Concrete request 2: what is 100 USD in euros."""
    rates = {"base": "USD", "rates": {"EUR": 0.92, "INR": 83.0, "AED": 3.67}}
    with patch("urllib.request.urlopen", _mock_urlopen(rates)):
        result = _currency_converter(
            amount=100, from_currency="USD", to_currency="EUR"
        )
    assert not result.startswith("error:")
    assert "100 USD" in result
    assert "92.0000 EUR" in result
    assert "1 USD = 0.92 EUR" in result


def test_convert_50000_inr_to_usd():
    """Concrete request 3: convert 50000 INR to USD."""
    rates = {"base": "INR", "rates": {"USD": 0.012, "EUR": 0.011, "AED": 0.044}}
    with patch("urllib.request.urlopen", _mock_urlopen(rates)):
        result = _currency_converter(
            amount=50000, from_currency="INR", to_currency="USD"
        )
    assert not result.startswith("error:")
    assert "50000 INR" in result
    assert "600.0000 USD" in result
    assert "1 INR = 0.012 USD" in result


def test_decimal_amount():
    rates = {"base": "USD", "rates": {"INR": 83.5}}
    with patch("urllib.request.urlopen", _mock_urlopen(rates)):
        result = _currency_converter(
            amount=12.5, from_currency="usd", to_currency="inr"
        )
    assert "12.5 USD" in result
    assert "1043.7500 INR" in result


def test_same_currency():
    result = _currency_converter(amount=10, from_currency="USD", to_currency="USD")
    assert result == "10 USD = 10 USD (rate: 1)"


def test_unknown_target_currency():
    rates = {"base": "USD", "rates": {"EUR": 0.9}}
    with patch("urllib.request.urlopen", _mock_urlopen(rates)):
        result = _currency_converter(
            amount=10, from_currency="USD", to_currency="XYZ"
        )
    assert result.startswith("error:")
    assert "XYZ" in result


def test_invalid_currency_code():
    result = _currency_converter(amount=10, from_currency="US", to_currency="EUR")
    assert result.startswith("error:")
    assert "3-letter" in result


def test_api_failure():
    with patch(
        "urllib.request.urlopen",
        side_effect=OSError("network down"),
    ):
        result = _currency_converter(
            amount=10, from_currency="USD", to_currency="EUR"
        )
    assert result.startswith("error:")

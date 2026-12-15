"""Keep an eye on the model accounts, so an empty balance is noticed before a person is.

On 2026-12-15 DeepSeek ran out of credit and every reply failed for fifty
minutes: the three backups were all dead too (no credit, a retired model name,
a rejected key) and nothing had said so. Every half hour this asks each
configured provider, with the cheapest question it has, whether it would
answer:

  - a provider that would refuse is marked unhealthy, so no person's turn is
    spent finding that out (after each restart the first turn used to pay for a
    failed Claude call);
  - the operator gets an email when the main model is low or out of credit (at
    most one a day) and when no backup works (at most one a week).

Nothing here can affect a reply: every probe is best-effort.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import requests

_EVERY_S = 1800
_MARK = Path.home() / ".aanya" / "provider_watch.json"
_LOW_USD = 5.0
_T = 15


def _low_usd() -> float:
    try:
        return float(os.environ.get("AANYA_LOW_BALANCE_USD", "") or _LOW_USD)
    except ValueError:
        return _LOW_USD


def _key(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def probe(key: str) -> dict:
    """{ok: True|False|None, why, balance}. None = could not tell (network)."""
    try:
        if key == "deepseek":
            base = (os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").rstrip("/")
            r = requests.get(f"{base}/user/balance", timeout=_T, headers={"Authorization": f"Bearer {_key('DEEPSEEK_API_KEY')}"})
            if r.status_code != 200:
                return {"ok": False if r.status_code in (401, 402, 403) else None, "why": f"answered {r.status_code}"}
            d = r.json()
            usd = [float(b.get("total_balance") or 0) for b in d.get("balance_infos") or [] if b.get("currency") == "USD"]
            return {"ok": bool(d.get("is_available")), "why": "" if d.get("is_available") else "out of credit",
                    "balance": usd[0] if usd else None}
        if key == "openai":
            r = requests.get("https://api.openai.com/v1/models", timeout=_T, headers={"Authorization": f"Bearer {_key('OPENAI_API_KEY')}"})
        elif key == "gemini":
            r = requests.get("https://generativelanguage.googleapis.com/v1beta/openai/models", timeout=_T,
                             headers={"Authorization": f"Bearer {_key('GEMINI_API_KEY')}"})
        elif key == "claude":
            # The only way to see an empty Anthropic balance is to ask for one token.
            r = requests.post("https://api.anthropic.com/v1/messages", timeout=_T,
                              headers={"x-api-key": _key("ANTHROPIC_API_KEY"), "anthropic-version": "2023-06-01"},
                              json={"model": os.environ.get("AANYA_UTILITY_MODEL_CLAUDE") or "claude-haiku-4-5-20251001",
                                    "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]})
        else:
            return {"ok": None, "why": "no probe"}
        if r.status_code == 200:
            return {"ok": True, "why": ""}
        body = r.text.lower()
        if "credit" in body or "quota" in body or "billing" in body:
            return {"ok": False, "why": "out of credit"}
        if r.status_code in (401, 403):
            return {"ok": False, "why": "its key is rejected"}
        return {"ok": None, "why": f"answered {r.status_code}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": None, "why": type(exc).__name__}


def check() -> dict[str, dict]:
    """Probe every configured provider and update who may be picked."""
    from . import config

    out: dict[str, dict] = {}
    for key in config._API_KEY_ENV:
        if key not in ("deepseek", "openai", "claude", "gemini") or not config._has_api_key(key):
            continue
        res = out[key] = probe(key)
        if res["ok"] is False:
            config.mark_provider_unhealthy(key, ttl=_EVERY_S * 2.5)
        elif res["ok"] is True:
            config._unhealthy.pop(key, None)     # credits came back: use it again now
    return out


def problems(results: dict[str, dict], main: str) -> dict[str, str]:
    """What the operator should hear about: {kind: sentence}."""
    from .provider_errors import display_name

    found: dict[str, str] = {}
    m = results.get(main) or {}
    name = display_name(main)
    if m.get("ok") is False:
        found["main"] = f"{name}, the model aanya runs on, is not answering: {m.get('why')}."
    elif m.get("balance") is not None and m["balance"] < _low_usd():
        found["main"] = f"{name}, the model aanya runs on, has ${m['balance']:.2f} of credit left."
    others = {k: v for k, v in results.items() if k != main}
    if not any(v.get("ok") for v in others.values()) and any(v.get("ok") is False for v in others.values()):
        why = "; ".join(f"{display_name(k)}: {v.get('why') or 'unknown'}" for k, v in others.items())
        found["backup"] = f"No backup model works right now ({why}). If {name} stops, replies will fail."
    return found


_GAP = {"main": 20 * 3600, "backup": 7 * 86400}


def _tell(found: dict[str, str]) -> None:
    from . import deployment, notify

    if not found or not deployment.is_production():
        return
    try:
        sent = json.loads(_MARK.read_text())
    except Exception:
        sent = {}
    now = time.time()
    due = {k: v for k, v in found.items() if now - float(sent.get(k) or 0) > _GAP[k]}
    if not due:
        return
    to = (os.environ.get("AANYA_FEEDBACK_NOTIFY_TO") or os.environ.get("AANYA_WAITLIST_NOTIFY_TO")
          or "owner@example.com").strip()
    text = "\n\n".join(due.values())
    html = "".join(f"<p>{v}</p>" for v in due.values())
    subject = "aanya's model is low on credit" if "main" in due else "aanya has no working backup model"
    if notify.send_email(to, subject, html, text=text).get("ok"):
        sent.update({k: now for k in due})
        _MARK.parent.mkdir(parents=True, exist_ok=True)
        _MARK.write_text(json.dumps(sent))


def _loop() -> None:
    while True:
        try:
            from . import config

            results = check()
            main = config.resolve_provider_name(os.environ.get("MODEL_PROVIDER", "claude")) or "deepseek"
            found = problems(results, main)
            for v in found.values():
                print(f"[provider-watch] {v}", file=sys.stderr, flush=True)
            _tell(found)
        except Exception as exc:  # noqa: BLE001
            print(f"[provider-watch] warning: {exc}", file=sys.stderr, flush=True)
        time.sleep(_EVERY_S)


def start_background() -> None:
    threading.Thread(target=_loop, name="aanya-provider-watch", daemon=True).start()

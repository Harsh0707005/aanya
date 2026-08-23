"""Generic DOM-mutation watcher over aanya's own persistent automation
browser (see orchestrator/tools/browser_mcp.py) — the primitive behind BOTH
the X (Twitter) DM watcher and any future "watch this website for me" /
"tell me when this element appears" request. There is deliberately no
separate "x_dm" watcher TYPE: X DMs are just a built-in preset
(config={"preset": "x_dm"}) of this one generic type, so the same code path
that watches X also watches whatever page a user names next.

How detection actually works: an injected content-script can't call back
into a separate Python process out of band — that door was deliberately
closed when the old browse_chrome extension+native-bridge was retired (see
browser_mcp.py's own docstring: no more native messaging host, no more
Unix-socket bridge). So a MutationObserver installed on the page buffers
what it sees into a page-global array, and this watcher drains that buffer
over the existing `browser_evaluate` MCP tool every `poll_interval_seconds`.
Detection itself is instant — the observer fires the moment the DOM
changes — only the RELAY to the daemon is on a short interval, and unlike a
real polling watcher there is no per-check network/LLM cost: it's one local
CDP round trip to a page already open in a browser that was going to sit
there anyway.
"""

from __future__ import annotations

import json
import time

from ..base import BaseWatcher, register_watcher_type

_DEFAULT_POLL_SECONDS = 8
_MIN_POLL_SECONDS = 3

# Best-effort selectors for X/Twitter's DM inbox, based on its public
# data-testid attributes. X's markup can change without notice — if this
# preset stops firing, the fix is just updating these two strings (or the
# user can pass their own container_selector/item_selector directly).
_X_DM_PRESET = {
    "url": "https://x.com/messages",
    "container_selector": (
        '[data-testid="DmActivityContainer"], [aria-label="Timeline: Messages"], section[role="region"]'
    ),
    "item_selector": '[data-testid="conversation"]',
}


def _js_string_literal(value: str) -> str:
    """A Python repr() of a str already produces a valid JS string literal
    for anything we pass here (plain CSS selectors / no embedded backticks),
    so this just documents that assumption at each call site."""
    return json.dumps(value)


def _install_script(watcher_id: int, container_selector: str, item_selector: str) -> str:
    key = f"__aanyaWatch_{watcher_id}"
    return (
        "() => {"
        f"const KEY = {_js_string_literal(key)};"
        "if (window[KEY]) return JSON.stringify({installed: true, already: true});"
        f"const container = document.querySelector({_js_string_literal(container_selector)}) || document.body;"
        "const buf = [];"
        "window[KEY] = {buf};"
        "const obs = new MutationObserver((muts) => {"
        "  for (const m of muts) {"
        "    for (const node of m.addedNodes) {"
        "      if (node.nodeType !== 1) continue;"
        f"      const itemSel = {_js_string_literal(item_selector) if item_selector else 'null'};"
        "      let items = [];"
        "      if (itemSel) {"
        "        if (node.matches && node.matches(itemSel)) items.push(node);"
        "        if (node.querySelectorAll) items.push(...node.querySelectorAll(itemSel));"
        "      } else { items.push(node); }"
        "      for (const el of items) {"
        "        buf.push({text: (el.innerText || '').slice(0, 500), ts: Date.now()});"
        "      }"
        "    }"
        "  }"
        "});"
        "obs.observe(container, {childList: true, subtree: true});"
        "window[KEY].observer = obs;"
        "return JSON.stringify({installed: true, already: false});"
        "}"
    )


def _drain_script(watcher_id: int) -> str:
    key = f"__aanyaWatch_{watcher_id}"
    return (
        "() => {"
        f"const w = window[{_js_string_literal(key)}];"
        "if (!w) return JSON.stringify({installed: false, events: []});"
        "const out = w.buf.splice(0, w.buf.length);"
        "return JSON.stringify({installed: true, events: out});"
        "}"
    )


def _current_url_script() -> str:
    return "() => location.href"


def _parse_eval_json(text: str) -> dict:
    """browser_evaluate's exact text wrapping isn't something to assume —
    try a straight parse first, then salvage a JSON object out of whatever
    surrounding text the MCP tool added, rather than raising."""
    raw = (text or "").strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except (ValueError, TypeError):
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            parsed = json.loads(raw[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError):
            pass
    return {"installed": False, "events": [], "raw": raw[:300]}


@register_watcher_type("browser_dom")
class BrowserDomWatcher(BaseWatcher):
    description = (
        "Watches a page inside aanya's own automation browser for DOM "
        "changes via an injected MutationObserver, and fires with the new "
        "element(s)' text. The generic primitive for 'watch this website "
        "for me' / 'tell me when this element appears' — set url + "
        "container_selector (what to watch) + optional item_selector (what "
        "counts as a 'new thing' inside it). Built-in preset for X/Twitter "
        "DMs: pass config={'preset': 'x_dm'} and it fills in X's message-"
        "list selectors automatically."
    )
    config_schema = {
        "type": "object",
        "properties": {
            "preset": {
                "type": "string",
                "description": "Optional named preset, e.g. 'x_dm' for X/Twitter DMs — fills url/selectors automatically.",
            },
            "url": {"type": "string", "description": "Page to watch (navigated to on start if not already there)."},
            "container_selector": {
                "type": "string",
                "description": "CSS selector of the element whose subtree is observed for changes.",
            },
            "item_selector": {
                "type": "string",
                "description": "CSS selector matching a 'new thing' inside the container (e.g. one conversation row). If omitted, any added node is reported.",
            },
            "poll_interval_seconds": {
                "type": "integer",
                "description": f"How often to drain the browser-side event buffer, default {_DEFAULT_POLL_SECONDS}, minimum {_MIN_POLL_SECONDS}.",
            },
        },
        "required": [],
    }

    @classmethod
    def normalize_config(cls, config: dict) -> dict:
        config = dict(config or {})
        preset = str(config.get("preset") or "").strip().lower()
        if preset == "x_dm":
            merged = dict(_X_DM_PRESET)
            merged.update({k: v for k, v in config.items() if k != "preset" and v})
            return merged
        return config

    @classmethod
    def validate_config(cls, config: dict) -> "str | None":
        if not str(config.get("url", "")).strip():
            return "missing required config field: url (or pass config={'preset': 'x_dm'})"
        if not str(config.get("container_selector", "")).strip():
            return "missing required config field: container_selector (or pass config={'preset': 'x_dm'})"
        return None

    def _run(self) -> None:
        # Local import: browser_mcp mounts its whole tool set on import and
        # launches nothing until first use, but there's no reason for a
        # daemon running only a gmail_imap/web_page watcher to pay for it.
        from ...tools import browser_mcp

        url = str(self.config.get("url", "")).strip()
        container_sel = str(self.config.get("container_selector", "")).strip()
        item_sel = str(self.config.get("item_selector") or "").strip()
        interval = max(int(self.config.get("poll_interval_seconds") or _DEFAULT_POLL_SECONDS), _MIN_POLL_SECONDS)

        backoff = 5
        installed = False

        while not self._stop_event.is_set():
            try:
                problem = browser_mcp.ensure_browser_reachable()
                if problem:
                    raise RuntimeError(problem)
                server = browser_mcp._server()

                if not installed:
                    current = server.call("browser_evaluate", {"function": _current_url_script()})
                    if url not in (current.text or ""):
                        nav = server.call("browser_navigate", {"url": url})
                        if nav.is_error:
                            raise RuntimeError(nav.text)
                        time.sleep(2)  # let the SPA render before installing the observer
                    outcome = server.call(
                        "browser_evaluate", {"function": _install_script(self.watcher_id, container_sel, item_sel)}
                    )
                    if outcome.is_error:
                        raise RuntimeError(outcome.text)
                    installed = True
                    backoff = 5

                if self._stop_event.wait(interval):
                    break

                outcome = server.call("browser_evaluate", {"function": _drain_script(self.watcher_id)})
                if outcome.is_error:
                    raise RuntimeError(outcome.text)
                parsed = _parse_eval_json(outcome.text)
                if not parsed.get("installed"):
                    # Page was navigated away, reloaded, or the observer was
                    # otherwise lost — reinstall on the next loop.
                    installed = False
                    continue
                for event in parsed.get("events") or []:
                    self.emit({"source": "browser_dom", "url": url, **event})
                self._last_error = None
            except Exception as exc:  # noqa: BLE001 — one bad poll must not kill the watcher
                self._last_error = str(exc)
                installed = False
                if self._stop_event.wait(backoff):
                    break
                backoff = min(backoff * 2, 120)

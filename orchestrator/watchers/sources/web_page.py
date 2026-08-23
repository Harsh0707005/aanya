"""Generic lightweight page-change watcher — a plain periodic HTTP fetch plus
a script/style-stripped text hash diff. No browser needed, so it's the cheap
default for "watch this URL and tell me when it changes": one GET every
`interval_seconds`, no LLM cost per check. For anything that needs real DOM/
JS rendering or a precise CSS-selected element, use the `browser_dom`
watcher type instead — this one only ever sees the raw HTTP response body.
"""

from __future__ import annotations

import hashlib
import re

import requests

from ..base import BaseWatcher, register_watcher_type

_TAG_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_MARKUP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_DEFAULT_INTERVAL_SECONDS = 300
_MIN_INTERVAL_SECONDS = 60


def _visible_text(html: str) -> str:
    text = _TAG_RE.sub(" ", html)
    text = _MARKUP_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


@register_watcher_type("web_page")
class WebPageWatcher(BaseWatcher):
    description = (
        "Watches a URL for changes with a lightweight periodic HTTP fetch (no "
        "live browser) and fires when the page's visible text changes. Good "
        "default for 'watch this page/site and tell me when it changes'. "
        "Optionally only fires when the new content contains a given "
        "keyword. For a page that needs JS rendering, login, or a precise "
        "element, use browser_dom instead."
    )
    config_schema = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "URL to watch."},
            "interval_seconds": {
                "type": "integer",
                "description": f"How often to check, minimum {_MIN_INTERVAL_SECONDS}, default {_DEFAULT_INTERVAL_SECONDS}.",
            },
            "keyword": {
                "type": "string",
                "description": "Optional — only fire if the changed content contains this substring (case-insensitive).",
            },
        },
        "required": ["url"],
    }

    def _run(self) -> None:
        url = str(self.config.get("url", "")).strip()
        interval = max(int(self.config.get("interval_seconds") or _DEFAULT_INTERVAL_SECONDS), _MIN_INTERVAL_SECONDS)
        keyword = str(self.config.get("keyword") or "").strip().lower()

        last_hash: str | None = None
        last_text = ""
        first = True

        while not self._stop_event.is_set():
            try:
                resp = requests.get(url, timeout=20, headers={"User-Agent": "aanya-watcher/1.0"})
                resp.raise_for_status()
                text = _visible_text(resp.text)
                digest = hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()
                if first:
                    last_hash, last_text, first = digest, text, False
                elif digest != last_hash:
                    if not keyword or keyword in text.lower():
                        self.emit(
                            {
                                "source": "web_page",
                                "url": url,
                                "snippet": text[:1000],
                                "previous_snippet": last_text[:1000],
                            }
                        )
                    last_hash, last_text = digest, text
                self._last_error = None
            except Exception as exc:  # noqa: BLE001 — one bad fetch must not kill the watcher
                self._last_error = str(exc)

            if self._stop_event.wait(interval):
                break

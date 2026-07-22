"""Search the web using SerpAPI."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

from .base import Tool
from .registry import register

_SERPAPI_URL = "https://serpapi.com/search.json"
_MAX_RESULTS = 100
_DEFAULT_NUM_RESULTS = 10
_DEFAULT_GOOGLE_DOMAIN = "google.com"
_DEFAULT_LANGUAGE = "en"


def _web_search(
    query: str,
    num_results: int = _DEFAULT_NUM_RESULTS,
    google_domain: str = _DEFAULT_GOOGLE_DOMAIN,
    language: str = _DEFAULT_LANGUAGE,
) -> str:
    api_key = os.environ.get("SERP_API_KEY", "").strip()
    if not api_key:
        return "error: SERP_API_KEY environment variable is not set"

    q = str(query).strip() if query is not None else ""
    if not q:
        return "error: query is required and cannot be empty"

    try:
        num = int(num_results)
    except (TypeError, ValueError):
        num = _DEFAULT_NUM_RESULTS
    num = max(1, min(num, _MAX_RESULTS))

    domain = str(google_domain).strip() if google_domain else _DEFAULT_GOOGLE_DOMAIN
    if not domain:
        domain = _DEFAULT_GOOGLE_DOMAIN

    lang = str(language).strip() if language else _DEFAULT_LANGUAGE
    if not lang:
        lang = _DEFAULT_LANGUAGE

    params = {
        "engine": "google",
        "q": q,
        "api_key": api_key,
        "num": str(num),
        "google_domain": domain,
        "hl": lang,
    }

    url = f"{_SERPAPI_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, method="GET")

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        return f"error: SerpAPI HTTP {exc.code}: {detail or exc.reason}"
    except urllib.error.URLError as exc:
        return f"error: SerpAPI request failed: {exc.reason}"
    except Exception as exc:  # noqa: BLE001 — never raise out of a tool handler
        return f"error: SerpAPI request failed: {exc}"

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return "error: SerpAPI returned invalid JSON"

    if isinstance(data.get("error"), str):
        return f"error: SerpAPI error: {data['error']}"

    organic = data.get("organic_results") or []
    search_results = []
    for item in organic[:num]:
        if not isinstance(item, dict):
            continue
        search_results.append(
            {
                "title": item.get("title", ""),
                "snippet": item.get("snippet", ""),
                "link": item.get("link", ""),
                "position": item.get("position"),
            }
        )

    search_info = data.get("search_information") or {}
    total = search_info.get("total_results")
    if total is None:
        total = search_info.get("total_results_count")

    result = {
        "search_results": search_results,
        "search_parameters": {
            "query": q,
            "num_results": num,
            "google_domain": domain,
            "language": lang,
        },
        "total_results_count": total,
    }

    return json.dumps(result, indent=2)


register(
    Tool(
        name="web_search",
        description=(
            "Search the web using SerpAPI. Returns search results with titles, "
            "snippets, and URLs. Use this to find current information, articles, "
            "news, and web content in real-time."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The search text to look up on the web.",
                },
                "num_results": {
                    "type": "integer",
                    "description": (
                        "How many results to return (default 10, maximum 100)."
                    ),
                },
                "google_domain": {
                    "type": "string",
                    "description": (
                        'Google domain to search, e.g. "google.com", '
                        '"google.co.uk", "google.com.au" (default "google.com").'
                    ),
                },
                "language": {
                    "type": "string",
                    "description": (
                        'Result language code such as "en", "es", "fr" '
                        '(default "en").'
                    ),
                },
            },
            "required": ["query"],
        },
        handler=_web_search,
    )
)

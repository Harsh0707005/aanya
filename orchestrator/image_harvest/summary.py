"""Text-only LLM compression of occurrence metadata → ``occurrences.summary``.

NEVER sends image pixels or bytes to any model — Phase 5 is out of scope.
Gated by ``IMAGE_HARVEST_SUMMARY_ENABLED`` (default false); degrades when
no provider is configured or a call fails.
"""

from __future__ import annotations

import os
from typing import Any, Optional

from orchestrator.providers.base import Message


def summary_enabled() -> bool:
    raw = (os.environ.get("IMAGE_HARVEST_SUMMARY_ENABLED") or "false").strip().lower()
    return raw in ("1", "true", "yes", "on")


def max_calls() -> int:
    try:
        return int(os.environ.get("IMAGE_HARVEST_SUMMARY_MAX_CALLS") or "50")
    except ValueError:
        return 50


def compose_prompt(signals: dict[str, Any]) -> str:
    """Build the text-only prompt. Must never include base64 / raw bytes."""
    lines = [
        "Compress the following image-context TEXT into ONE short human-readable",
        "description (≤200 characters). Use only these signals — there is no image.",
        "",
    ]
    for key in (
        "alt",
        "title",
        "aria_label",
        "figcaption",
        "nearby_text",
        "page_title",
        "page_url",
        "image_url",
        "filename",
    ):
        val = (signals.get(key) or "").strip()
        if val:
            lines.append(f"{key}: {val}")
    lines.append("")
    lines.append("Reply with only the description, no quotes or preamble.")
    return "\n".join(lines)


def summarize_one(signals: dict[str, Any], provider=None) -> Optional[tuple[str, str]]:
    """Return (summary, model_name) or None on skip/failure."""
    if not summary_enabled():
        return None
    # Refuse if anything looks like embedded image bytes.
    blob = " ".join(str(v) for v in signals.values() if v)
    if "data:image" in blob.lower() or "base64," in blob.lower():
        # Strip those fields rather than sending them.
        signals = {
            k: v
            for k, v in signals.items()
            if k != "image_url" or not str(v).lower().startswith("data:")
        }
    prompt = compose_prompt(signals)
    # Hard guard: the prompt itself must not contain base64 payloads.
    if "base64," in prompt.lower() or len(prompt) > 8000:
        return None
    try:
        if provider is None:
            from orchestrator.config import load_provider

            provider = load_provider()
    except Exception:
        return None
    try:
        resp = provider.complete(
            [Message(role="user", content=prompt)],
            tools=None,
            system=(
                "You write short image descriptions from textual context only. "
                "Never invent details not supported by the provided text."
            ),
        )
        # ModelProvider.Response uses `.content` (not `.text`).
        text = (getattr(resp, "content", None) or getattr(resp, "text", None) or "").strip()
        if not text:
            return None
        if len(text) > 240:
            text = text[:239].rstrip() + "…"
        model = (
            getattr(resp, "model", None)
            or getattr(provider, "model", None)
            or os.environ.get("IMAGE_HARVEST_SUMMARY_MODEL", "default")
        )
        return text, str(model)
    except Exception:
        return None


def run_summary_pass(run_id: int, *, store_mod=None, provider=None) -> dict:
    """Summarise occurrences missing a summary. Returns a small stats dict."""
    store = store_mod or __import__(
        "orchestrator.image_harvest.store", fromlist=["store"]
    )
    out = {"attempted": 0, "written": 0, "skipped": "ok"}
    if not summary_enabled():
        out["skipped"] = "IMAGE_HARVEST_SUMMARY_ENABLED is false"
        return out
    try:
        if provider is None:
            from orchestrator.config import load_provider

            provider = load_provider()
    except Exception as exc:
        out["skipped"] = f"no provider: {exc}"
        return out

    cap = max_calls()
    rows = store.occurrences_needing_summary(run_id, limit=cap)
    for row in rows:
        out["attempted"] += 1
        result = summarize_one(row, provider=provider)
        if result is None:
            continue
        summary, model = result
        if store.update_occurrence_summary(row["id"], summary, model):
            out["written"] += 1
    return out

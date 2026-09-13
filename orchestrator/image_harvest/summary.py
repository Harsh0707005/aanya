"""Text-only LLM compression of occurrence metadata → structured names/context.

NEVER sends image pixels or bytes to any model — Phase 5 is out of scope.
Gated by ``IMAGE_HARVEST_SUMMARY_ENABLED`` (default false); degrades when
no provider is configured or a call fails.

When disabled, callers still use ``names.extract_names_heuristic`` offline.
When enabled, the LLM returns structured JSON that is MERGED with the
heuristic result (never a wholesale replace).
"""

from __future__ import annotations

import os
from typing import Any, Optional

from orchestrator.providers.base import Message

from . import names


def summary_enabled() -> bool:
    # Default ON (was off): measured in production at 0/46,338 occurrences
    # ever summarised because this was opt-in and never opted into. Text-only
    # metadata to the LLM is allowed by policy — image pixels are still never
    # sent (see the module docstring / run_summary_pass, which only ever
    # reads alt/title/caption/nearby_text, never image bytes).
    raw = (os.environ.get("IMAGE_HARVEST_SUMMARY_ENABLED") or "true").strip().lower()
    return raw in ("1", "true", "yes", "on")


def max_calls() -> int:
    try:
        # Raised 50 → 300/run: at 50/run the backlog only grows across a
        # long-lived crawl with thousands of occurrences created per cycle.
        return int(os.environ.get("IMAGE_HARVEST_SUMMARY_MAX_CALLS") or "300")
    except ValueError:
        return 300


def compose_prompt(signals: dict[str, Any]) -> str:
    """Legacy one-line description prompt (kept for tests / fallback)."""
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


def compose_structured_prompt(signals: dict[str, Any]) -> str:
    """Prompt asking for JSON: description, person_names, person_roles, context."""
    lines = [
        "From the following TEXTUAL image-context signals ONLY (there is no image),",
        "extract structured metadata. Reply with a single JSON object, no markdown,",
        "with exactly these keys:",
        '  "description": short human-readable description (≤200 chars),',
        '  "person_names": array of named individuals (display casing, no honorifics),',
        '  "person_roles": array of roles/honorifics (e.g. "Prime Minister", "Dr."),',
        '  "context": why they appear / what they are doing (short phrase).',
        "Do not invent names not supported by the text. Empty arrays are fine.",
        "",
    ]
    for key in (
        "alt",
        "title",
        "aria_label",
        "figcaption",
        "caption",
        "nearby_text",
        "page_title",
        "page_topic",
        "page_url",
        "image_url",
        "filename",
        "seed",
    ):
        val = (signals.get(key) or "").strip()
        if val:
            lines.append(f"{key}: {val}")
    # Hint known heuristic names so the model can refine rather than start blank.
    heur_names = signals.get("_heuristic_names") or []
    heur_roles = signals.get("_heuristic_roles") or []
    if heur_names:
        lines.append(f"heuristic_person_names: {', '.join(heur_names)}")
    if heur_roles:
        lines.append(f"heuristic_person_roles: {', '.join(heur_roles)}")
    lines.append("")
    lines.append("JSON only.")
    return "\n".join(lines)


def _strip_binary_signals(signals: dict[str, Any]) -> dict[str, Any]:
    blob = " ".join(str(v) for v in signals.values() if v)
    if "data:image" in blob.lower() or "base64," in blob.lower():
        return {
            k: v
            for k, v in signals.items()
            if k != "image_url" or not str(v).lower().startswith("data:")
        }
    return signals


def summarize_one(signals: dict[str, Any], provider=None) -> Optional[tuple[str, str]]:
    """Return (summary, model_name) or None on skip/failure.

    Legacy path: plain description string. Prefer ``enrich_occurrence`` for
    structured names+context.
    """
    if not summary_enabled():
        return None
    signals = _strip_binary_signals(dict(signals))
    prompt = compose_prompt(signals)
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


def enrich_occurrence(
    signals: dict[str, Any],
    *,
    provider=None,
    heuristic: names.NameExtraction | None = None,
) -> names.NameExtraction:
    """Heuristic always; optional LLM structured pass merged on top.

    Safe when summary is disabled — returns the heuristic (or extracts one).
    """
    base = heuristic or names.extract_names_heuristic(signals)
    if not summary_enabled():
        return base

    signals = _strip_binary_signals(dict(signals))
    signals["_heuristic_names"] = list(base.person_names)
    signals["_heuristic_roles"] = list(base.person_roles)
    prompt = compose_structured_prompt(signals)
    if "base64," in prompt.lower() or len(prompt) > 8000:
        return base
    try:
        if provider is None:
            from orchestrator.config import load_provider

            provider = load_provider()
    except Exception:
        return base
    try:
        resp = provider.complete(
            [Message(role="user", content=prompt)],
            tools=None,
            system=(
                "You extract person names, roles, and context from textual image "
                "metadata only. Reply with JSON only. Never invent unsupported names. "
                "Never request or describe image pixels."
            ),
        )
        text = (getattr(resp, "content", None) or getattr(resp, "text", None) or "").strip()
        if not text:
            return base
        llm = names.parse_llm_structured(text)
        if llm is None:
            return base
        model = (
            getattr(resp, "model", None)
            or getattr(provider, "model", None)
            or os.environ.get("IMAGE_HARVEST_SUMMARY_MODEL", "default")
        )
        merged = names.merge_extractions(base, llm)
        if not merged.description and llm.description:
            merged.description = llm.description
        merged.summary_json = dict(merged.summary_json or {})
        merged.summary_json["model"] = str(model)
        return merged
    except Exception:
        return base


def run_summary_pass(run_id: int, *, store_mod=None, provider=None) -> dict:
    """Summarise + structure occurrences missing a summary. Returns stats dict."""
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
        enriched = enrich_occurrence(row, provider=provider)
        description = enriched.description
        if not description:
            # Fall back to legacy one-liner if structured parse had no description.
            legacy = summarize_one(row, provider=provider)
            if legacy:
                description, _model = legacy
        if not description and not enriched.person_names and not enriched.context:
            continue
        model = (enriched.summary_json or {}).get("model") or os.environ.get(
            "IMAGE_HARVEST_SUMMARY_MODEL", "default"
        )
        if store.update_occurrence_summary(
            row["id"],
            description or (enriched.context or "")[:200],
            str(model),
            person_names=enriched.person_names or None,
            person_roles=enriched.person_roles or None,
            context=enriched.context or None,
            names_source=enriched.names_source or None,
            summary_json=enriched.summary_json or None,
        ):
            out["written"] += 1
    return out

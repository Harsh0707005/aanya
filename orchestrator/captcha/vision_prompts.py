"""Prompt builders + response parser for the vision passes used in CAPTCHA
solving. Every prompt demands STRICT JSON with an explicit confidence and
reason, so solve.py can parse the reply mechanically rather than guessing
intent from prose — and every prompt includes an explicit escape hatch
("misaligned" / low confidence) so the model can say "I'm not sure" instead
of being forced into a guess.
"""
from __future__ import annotations

import json

_JSON_RULES = (
    "Respond with ONLY a single JSON object — no prose before or after, no markdown "
    "code fences. If you are not sure, still answer with your best guess and reflect "
    "your uncertainty honestly in the confidence field."
)


def structure_prompt(dom_prompt_text: str | None) -> str:
    """Pass A: ask what shape the challenge is (grid vs single image vs
    text) and how many rows/cols — vision models read this off an image
    reliably, which is the whole reason this is asked visually rather than
    assumed (there is no DOM to count cells from)."""
    known = f'The page itself reports this instruction text: "{dom_prompt_text}". ' if dom_prompt_text else ""
    return (
        "This image is a visual CAPTCHA challenge (an hCaptcha/reCAPTCHA-style puzzle). "
        f"{known}"
        "Look at the image and report its structure — is it a grid of separate tiles, one "
        "single image, or a text/character challenge, and if a grid, how many rows and "
        "columns of tiles it has. "
        + _JSON_RULES
        + "\nJSON shape:\n"
        + json.dumps(
            {
                "kind": "grid|single_image|text",
                "rows": "integer number of grid rows (use 1 if not a grid)",
                "cols": "integer number of grid columns (use 1 if not a grid)",
                "prompt": "the instruction text, confirmed or corrected from what's given above",
                "confidence": "0.0-1.0",
                "reason": "one short sentence",
            }
        )
    )


def select_prompt(instruction: str, rows: int, cols: int) -> str:
    """Pass B: given a NUMBERED overlay (never raw pixel coordinates), which
    cells satisfy the instruction."""
    n = rows * cols
    return (
        f"This image is a {rows}x{cols} grid captcha challenge, upscaled and overlaid with a "
        f"RED numbered grid — cells are numbered 1 to {n}, left-to-right then top-to-bottom, "
        "with the number printed at each cell's center. "
        f'The instruction is: "{instruction}". '
        "Pick every cell index that satisfies the instruction. Answer with the PRINTED CELL "
        "NUMBERS only — never pixel coordinates or a description of a location. "
        "If the numbered overlay does not appear to line up with the actual image tiles/content "
        "(e.g. numbers sit on a border between two things, or the whole grid looks shifted), set "
        '"misaligned" to true and explain why in "reason" instead of guessing cells. '
        + _JSON_RULES
        + "\nJSON shape:\n"
        + json.dumps(
            {
                "cells": "[list of integer cell numbers, 1-indexed, matching the instruction]",
                "confidence": "0.0-1.0",
                "misaligned": "true|false",
                "reason": "one short sentence",
            }
        )
    )


def tiebreak_prompt(instruction: str, criterion: str, track_stats: list[dict]) -> str:
    """Class 2 tie-break: only called when the CV pick was ambiguous (see
    imageops.pick_mover's `ambiguous` flag). Vision gets the CV numbers
    alongside the composite image — it is a second opinion informed by real
    measurements, not a blind guess from stills (a raw contact sheet of
    frames alone is known-weak, ~55-65%)."""
    lines = [
        f"  {row['label']}: mean_speed={row['mean_speed']:.1f}px/frame, "
        f"vertical_amplitude={row['vertical_amplitude']:.1f}px, "
        f"path_length={row['path_length']:.1f}px, curvature={row['curvature']:.2f}"
        for row in track_stats
    ]
    stats_block = "\n".join(lines)
    return (
        "This image is a composite built from an animated CAPTCHA: the last video frame, with "
        "each tracked moving character/object outlined in a colored box, its recent movement "
        "traced as a colored trail line, and labeled with a single letter. "
        f'The instruction is: "{instruction}" (the relevant criterion is: {criterion}). '
        "Computer-vision motion tracking already measured these numbers for each labeled track — "
        f"trust them over eyeballing the stills, they are more reliable:\n{stats_block}\n"
        "The CV numbers alone were close/ambiguous between the top candidates, so use the image "
        "together with these numbers to make the final call. Answer with exactly ONE letter. "
        + _JSON_RULES
        + "\nJSON shape:\n"
        + json.dumps(
            {
                "letter": "the single chosen letter, e.g. 'A'",
                "confidence": "0.0-1.0",
                "reason": "one short sentence",
            }
        )
    )


# A curated, deliberately short list of common refusal phrasings — checked
# ONLY when `parse_json_response` already failed to find a JSON object (see
# `looks_like_refusal`'s own docstring for why that ordering matters). Not
# an attempt to catch every possible refusal wording; just enough to tell a
# genuine decline apart from a malformed/empty reply so a caller can report
# the truth instead of fabricating a choice from it.
_REFUSAL_MARKERS = (
    "i can't help",
    "i cannot help",
    "i can't assist",
    "i cannot assist",
    "i'm not able to",
    "i am not able to",
    "i won't be able to",
    "i will not be able to",
    "unable to help with",
    "unable to analyze",
    "unable to analyse",
    "i can't analyze",
    "i cannot analyze",
    "i can't analyse",
    "i cannot analyse",
    "i can't provide",
    "i cannot provide",
    "i'm sorry, but i can't",
    "i'm sorry, but i cannot",
    "i am sorry, but i can't",
    "i am sorry, but i cannot",
    "against my guidelines",
    "against our guidelines",
    "i must decline",
    "i don't think i should",
    "not something i can help with",
    "i'm not comfortable",
    "i am not comfortable",
    "can't help with that request",
    "cannot help with that request",
    "i can't complete this request",
    "i cannot complete this request",
)


def looks_like_refusal(text: str | None) -> bool:
    """True if `text` reads like a model REFUSAL rather than a malformed or
    empty JSON reply. Deliberately only ever checked by callers AFTER
    `parse_json_response` has already returned `None` for the same text —
    a genuine refusal never happens to also contain the strict JSON object
    this pipeline demands, so this can't misclassify a legitimate answer;
    it only distinguishes between the two REASONS a reply failed to parse.

    Plain, curated substring matching against `_REFUSAL_MARKERS` — not an
    attempt at exhaustive refusal detection, just enough that a caller can
    honestly report `vision_refused` instead of treating a decline as
    "no grid detected" or silently proceeding with a fabricated guess.
    """
    t = (text or "").strip().lower()
    if not t:
        return False
    return any(marker in t for marker in _REFUSAL_MARKERS)


def parse_json_response(text: str) -> dict | None:
    """Pull a JSON object out of a vision model's reply, tolerating a
    markdown code fence or stray prose around it (models don't always obey
    "no prose" perfectly)."""
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = raw.strip("`")
        if "\n" in raw:
            first, rest = raw.split("\n", 1)
            if first.strip().lower() in ("json", ""):
                raw = rest
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None

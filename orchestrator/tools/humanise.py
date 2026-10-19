"""humanise — a registered aanya tool that rewrites a block of text to read
less like default LLM output, and reports what it changed.

Two stages. Stage 1 is a DETERMINISTIC, pure-Python pass: typography/interface
cleanup, a conservative AI-lexicon swap, transition thinning, dash/semicolon
reduction, boilerplate removal, and (at higher levels) sentence/paragraph
restructuring. Stage 2 is an OPTIONAL LLM rewrite that re-plans sentence shape
and information order; it is OFF unless the AANYA_HUMANISE env flag selects it,
and every LLM rewrite is verified mechanically (entity/number/code/URL/quote/
citation multiset + negation count) and discarded in favour of the Stage-1
text if it dropped or invented anything.

IMPORTANT: this tool is invoked only when the model explicitly calls it. It is
NOT wired into the normal reply/turn pipeline — ordinary answers are never
passed through it.

Honest framing (same as docs/humanise.md): a deterministic pass measurably
reduces fingerprints but CANNOT guarantee any detector scores the result
human. Detectors collapse under paraphrase (the dossier records DetectGPT's
TPR@1%FPR falling 70.3%→4.6% under DIPPER) and optimal detection is bounded
(Sadasivan et al.). The goal is measurable signal improvement with meaning
preserved, not undetectability. The strongly-supported targets are interface
artefacts and excess vocabulary; burstiness, triadic lists and "AI words" are
weak or folklore and are treated conservatively.
"""

from __future__ import annotations

from .base import Tool
from .registry import register
from ..humanise.config import load_rules
from ..humanise.pipeline import process, STAGE_OFF, STAGE_DETERMINISTIC, STAGE_LLM
from ..humanise import report as _report

_STAGE_MAP = {
    "off": STAGE_OFF,
    "deterministic": STAGE_DETERMINISTIC,
    "deterministic+llm": STAGE_LLM,
    "llm": STAGE_LLM,
}

# Top-level data tables in rules.json that rule families read via ctx.rules[name]
# (floors/caps live under rules["rules"] instead). Building a level-filtered
# "profile" from floors alone drops these and raises KeyError — notably
# openers.apply → ctx.rules["openers"].
_FAMILY_DATA_KEYS = (
    "typography",
    "lexicon",
    "transitions",
    "contractions",
    "openers",
    "boilerplate",
    "nominalisation",
    "tricolon",
    "abbreviations",
    "verb_markers",
)


def _full_rules() -> dict:
    """Return the bundled rules.json dict. Never invent a per-level profile —
    families like ``openers`` need their top-level data tables intact."""
    rules = load_rules()
    missing = [k for k in _FAMILY_DATA_KEYS if k not in rules]
    if missing:
        raise KeyError(
            f"humanise rules.json missing family data key(s): {missing!r} "
            f"(pass the full load_rules() dict, not a floor-only profile)"
        )
    return rules


def _fail_open(text: str, exc: BaseException) -> str:
    """Internal failure: preserve the caller's text byte-for-byte.

    Invalid caller input (empty / non-string text, unknown level) is handled
    before this runs and may return a short ``error:`` string — there is no
    text to preserve. Anything that blows up inside process/report must never
    replace the user's text with an exception message.
    """
    return f"[humanise degraded={type(exc).__name__}]\n\n{text}"


def _humanise(text: str, level: str = "standard", stage: str = "", markdown: bool = True,
              report: bool = False) -> str:
    # Caller-input validation — short corrective errors are correct here
    # (there is no trustworthy text to return).
    if not isinstance(text, str) or text.strip() == "":
        return "error: 'text' must be a non-empty string"
    if level not in ("light", "standard", "heavy"):
        return "error: 'level' must be one of light, standard, heavy"
    chosen = _STAGE_MAP.get((stage or "").strip().lower()) if stage else None
    # Always pass the full rules dict. A prior wrapper path built a
    # level-filtered profile from rules["rules"] floors only, which omitted
    # top-level family data (notably ``openers``) and raised KeyError when
    # the openers rule ran via the registered tool.
    try:
        result = process(
            text,
            level=level,
            markdown=bool(markdown),
            stage=chosen,
            rules=_full_rules(),
        )
        if report:
            rep = _report.render_report(result, source_text=text)
            return result.text + "\n\n---\n" + rep
        # Always surface what actually happened, concisely, so the caller can
        # see it ran and whether the LLM stage was used/fell back.
        header_bits = [f"stage={result.stage}"]
        if result.rule_counts:
            header_bits.append("rules=" + ",".join(f"{k}:{v}" for k, v in result.rule_counts.items()))
        if result.llm_used:
            header_bits.append("llm=used" if not result.llm_fell_back
                               else f"llm=fell_back({result.llm_fallback_reason[:80]})")
        return "[humanise " + " ".join(header_bits) + "]\n\n" + result.text
    except Exception as exc:  # fail open: never replace the caller's text
        return _fail_open(text, exc)


register(
    Tool(
        name="humanise",
        description=(
            "Rewrite a block of text so it reads less like default AI output, preserving meaning "
            "exactly. Use ONLY when the user explicitly asks to de-AI / humanise / reduce the "
            "'AI tells' in a specific piece of text they provide — never on your normal replies. "
            "Stage 1 is deterministic (typography/interface cleanup, a conservative AI-lexicon "
            "swap, transition thinning, dash/semicolon reduction, boilerplate removal, and at "
            "'heavy' sentence/paragraph restructuring). Stage 2 is an optional LLM rewrite "
            "(sentence shape + information order); it is off unless the server enables it and "
            "every rewrite is mechanically verified to have added/dropped no number, name, date, "
            "quote, code span, URL or citation (falling back to the deterministic output "
            "otherwise). Numbers, names, dates, code, URLs, paths, quotes and citations are never "
            "altered. Honest limit: this measurably reduces fingerprints but CANNOT guarantee any "
            "detector scores the result as human — detectors collapse under paraphrase and optimal "
            "detection is bounded. Returns the rewritten text with a short header of what changed."
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "The text to rewrite. Markdown is understood by default."},
                "level": {
                    "type": "string",
                    "enum": ["light", "standard", "heavy"],
                    "description": "Deterministic aggressiveness. light = typography+lexicon only; "
                                   "standard = + transition/punctuation/boilerplate/contraction/paragraph edits; "
                                   "heavy = + sentence split/join, nominalisation→verb, tricolon and shape edits. Default standard.",
                },
                "stage": {
                    "type": "string",
                    "enum": ["off", "deterministic", "deterministic+llm"],
                    "description": "Optional override of which stages run. Omit to use the server default "
                                   "(AANYA_HUMANISE). 'deterministic+llm' additionally runs the verified LLM rewrite.",
                },
                "markdown": {"type": "boolean", "description": "Treat the text as markdown (default true). Set false for plain text."},
                "report": {"type": "boolean", "description": "Append a readable before/after metrics + diff report (default false)."},
            },
            "required": ["text"],
        },
        handler=_humanise,
    )
)

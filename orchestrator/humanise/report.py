"""Before/after reporting. Renders a readable metrics table and serialises to
JSON; compares the three paths side by side (raw → deterministic-only →
deterministic+LLM) so the numbers show what the LLM stage actually buys,
including its cost and latency; and produces a per-rule count table and a
unified diff with the reason for each change.

Pure formatting over already-computed Metrics / RewriteResult — no model
calls, no I/O.
"""

from __future__ import annotations

import difflib
import json
from dataclasses import asdict

from .metrics import Metrics

# (attribute, label, lower_is_more_human_direction) — direction is for the
# reader only; dossier strength is annotated in docs, not asserted here.
_ROWS = [
    ("word_count", "words", ""),
    ("sentence_count", "sentences", ""),
    ("sentence_mean", "sentence length mean", ""),
    ("sentence_stdev", "sentence length stdev", "higher = more varied"),
    ("burstiness", "burstiness (mean |Δ|)", "higher = more varied"),
    ("paragraph_cv", "paragraph length CV", "higher = more varied"),
    ("ai_lexicon_per_1000", "AI-lexicon /1000", "lower"),
    ("transition_per_1000", "generic transitions /1000", "lower"),
    ("dash_semicolon_per_1000", "em-dash+semicolon /1000", "lower"),
    ("contraction_per_1000", "contractions /1000", "higher"),
    ("repeated_opener_rate", "repeated openers", "lower"),
    ("triadic_per_1000", "triadic lists /1000", "lower"),
    ("ttr", "TTR (length-dependent)", ""),
    ("mtld", "MTLD (length-robust)", ""),
]


def _fmt(v):
    if isinstance(v, float):
        return f"{v:.3g}"
    return str(v)


def compare_table(paths: dict[str, Metrics]) -> str:
    """``paths``: ordered {label: Metrics}. Renders one column per path."""
    labels = list(paths)
    head = ["metric"] + labels + ["note"]
    rows = [head]
    for attr, label, note in _ROWS:
        row = [label] + [_fmt(getattr(paths[l], attr)) for l in labels] + [note]
        rows.append(row)
    widths = [max(len(r[i]) for r in rows) for i in range(len(head))]
    out = []
    for ri, r in enumerate(rows):
        out.append("  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip())
        if ri == 0:
            out.append("  ".join("-" * widths[i] for i in range(len(head))))
    return "\n".join(out)


def rule_count_table(rule_counts: dict) -> str:
    if not rule_counts:
        return "(no rules applied)"
    w = max((len(k) for k in rule_counts), default=4)
    return "\n".join(f"  {k.ljust(w)}  {v}" for k, v in sorted(rule_counts.items()))


def unified_diff(before: str, after: str, label_before="raw", label_after="result", n=1) -> str:
    diff = difflib.unified_diff(
        before.splitlines(), after.splitlines(),
        fromfile=label_before, tofile=label_after, lineterm="", n=n,
    )
    return "\n".join(diff)


def change_log(changes: list[dict]) -> str:
    if not changes:
        return "(no changes)"
    out = []
    for c in changes:
        before = (c.get("before") or "").replace("\n", " ")
        after = (c.get("after") or "").replace("\n", " ")
        out.append(f"  [{c['rule']}] {before!r} -> {after!r}  ({c['reason']})")
    return "\n".join(out)


def build_report(result, *, include_diff=True) -> dict:
    """Structured report dict for a RewriteResult. Includes the three-path
    comparison when the LLM stage ran (raw / deterministic / det+llm), else
    the two-path (raw / deterministic)."""
    paths = {
        "raw": result.metrics_before,
        "deterministic": result.metrics_after,
    }
    if result.llm_used:
        paths["deterministic+llm"] = result.metrics_llm or result.metrics_after

    rep = {
        "stage": result.stage,
        "rule_counts": result.rule_counts,
        "metrics": {k: asdict(v) for k, v in paths.items()},
        "llm": {
            "used": result.llm_used,
            "fell_back": result.llm_fell_back,
            "fallback_reason": result.llm_fallback_reason,
            "latency_s": result.llm_latency_s,
            "usage": result.llm_usage,
        },
    }
    if include_diff:
        rep["changes"] = result.changes
    return rep


def render_report(result, *, source_text: str, show_diff=True) -> str:
    """Human-readable multi-section report."""
    paths = {"raw": result.metrics_before, "deterministic": result.metrics_after}
    if result.llm_used:
        paths["deterministic+llm"] = result.metrics_llm or result.metrics_after

    lines = [f"stage: {result.stage}", "", "metrics (before → after):", compare_table(paths), ""]
    lines += ["rules applied:", rule_count_table(result.rule_counts), ""]
    if result.llm_used:
        llm = ["LLM stage:",
               f"  used: True   fell_back: {result.llm_fell_back}",
               f"  latency: {result.llm_latency_s}s",
               f"  usage: {json.dumps(result.llm_usage) if result.llm_usage else '(none reported)'}"]
        if result.llm_fell_back:
            llm.append(f"  fallback reason: {result.llm_fallback_reason}")
        lines += llm + [""]
    if show_diff:
        lines += ["diff (raw → result):", unified_diff(source_text, result.text), ""]
        lines += ["changes:", change_log(result.changes)]
    return "\n".join(lines)

"""Stage 1 orchestration: mask → segment → run each enabled rule family in a
fixed order → restore. Plus the public ``humanise`` entry point and the
RewriteResult/Change types. Stage 2 (optional LLM) lives in ``llm.py`` and is
invoked from here only when the level selects it; it can never run on the
flag-off path.
"""

from __future__ import annotations

import os
import random
from dataclasses import dataclass, field

from .changes import Change
from . import config as _cfg
from . import masking
from .segment import parse_blocks, join_blocks
from . import metrics as _metrics
from .rules import (
    typography as _typography,
    lexicon as _lexicon,
    transitions as _transitions,
    punctuation as _punctuation,
    contractions as _contractions,
    openers as _openers,
    boilerplate as _boilerplate,
    paragraphs as _paragraphs,
    sentences as _sentences,
    nominalisation as _nominalisation,
    tricolon as _tricolon,
    shapes as _shapes,
)


@dataclass
class RewriteResult:
    text: str
    metrics_before: "_metrics.Metrics"
    metrics_after: "_metrics.Metrics"
    rule_counts: dict
    changes: list
    # Stage 2 fields (empty / zero when the LLM pass did not run):
    stage: str = "deterministic"       # "deterministic" | "deterministic+llm"
    deterministic_text: str = ""        # Stage 1 output (always populated)
    llm_used: bool = False
    llm_fell_back: bool = False
    llm_fallback_reason: str = ""
    llm_latency_s: float = 0.0
    llm_usage: dict = field(default_factory=dict)
    metrics_llm: "object" = None        # Metrics of the final text when LLM ran
    llm_raw_text: str = ""              # the model's actual output, even when rejected (for auditing)


class _Ctx:
    def __init__(self, rules, level, enabled, rng, word_total):
        self.rules = rules
        self.level = level
        self._enabled = enabled
        self.rng = rng
        self.word_total = word_total
        self.changes: list[Change] = []
        self.counts: dict[str, int] = {}

    def enabled(self, name: str) -> bool:
        return _cfg.rule_enabled(self.rules, name, self.level, self._enabled)

    def param(self, name, key, default=None):
        return _cfg.rule_param(self.rules, name, key, default)

    def cap(self, per_1000: float) -> int:
        # Max applications allowed for a density cap over this document.
        return max(1, round(per_1000 * self.word_total / 1000.0))

    def record(self, change: Change):
        self.changes.append(change)
        self.counts[change.rule] = self.counts.get(change.rule, 0) + 1


# Rule order: line/word-level first (so structural rules see cleaned text),
# then structural, then shape. Each is a no-op unless enabled for the level.
_STAGE1_ORDER = [
    ("typography", _typography),
    ("lexicon", _lexicon),
    ("nominalisation", _nominalisation),
    ("transitions", _transitions),
    ("boilerplate", _boilerplate),
    ("punctuation", _punctuation),
    ("tricolon", _tricolon),
    ("contractions", _contractions),
    # openers AFTER sentences: opener runs are computed on the FINAL sentence
    # structure, so a join/split in the same pass cannot change which
    # sentences form a run (that broke idempotency when openers ran first).
    ("sentences", _sentences),
    ("openers", _openers),
    ("paragraphs", _paragraphs),
    ("shapes", _shapes),
]


def _run_stage1(text: str, level: str, seed: int, enabled, rules, markdown: bool) -> tuple[str, _Ctx, masking.Masked]:
    masked = masking.mask(text, markdown=markdown)
    word_total = _metrics.analyse(text, markdown=markdown).word_count or 1
    rng = random.Random(_stable_seed(seed, text, level))
    ctx = _Ctx(rules, level, enabled, rng, word_total)
    blocks = parse_blocks(masked.text, markdown=markdown)
    for name, mod in _STAGE1_ORDER:
        if not ctx.enabled(name):
            continue
        blocks = mod.apply(blocks, ctx)
    masked_out = join_blocks(blocks)
    restored = masked.restore(masked_out)
    return restored, ctx, masked


def _stable_seed(seed: int, text: str, level: str) -> int:
    import hashlib

    h = hashlib.sha256(f"{seed}\x00{level}\x00{text}".encode("utf-8")).hexdigest()
    return int(h[:16], 16)


def humanise(
    text: str,
    level: str = "standard",
    seed: int = 0,
    markdown: bool = True,
    *,
    enabled: set | None = None,
    rules: dict | None = None,
    llm=None,
) -> RewriteResult:
    """Deterministic, meaning-preserving humanising pass (Stage 1), with an
    optional LLM rewrite (Stage 2) selected by the ``AANYA_HUMANISE_LEVEL``
    env flag or an explicit ``llm`` config. Pure for a given
    ``(text, level, seed, markdown)`` on the Stage-1 path. See docs/humanise.md.
    """
    if level not in _cfg.LEVELS:
        raise ValueError(f"unknown level {level!r}")
    rules = rules if rules is not None else _cfg.load_rules()

    before = _metrics.analyse(text, markdown=markdown)
    stage1_text, ctx, _masked = _run_stage1(text, level, seed, enabled, rules, markdown)
    after = _metrics.analyse(stage1_text, markdown=markdown)

    result = RewriteResult(
        text=stage1_text,
        metrics_before=before,
        metrics_after=after,
        rule_counts=dict(sorted(ctx.counts.items())),
        changes=[c.__dict__ for c in ctx.changes],
        deterministic_text=stage1_text,
    )

    # Stage 2 is opt-in and additive. It runs only when a caller passes an
    # llm config AND it reports enabled(); it never runs on the default path.
    if llm is not None and getattr(llm, "enabled", False):
        from . import llm as _llm

        out = _llm.run_stage2(stage1_text, text, llm, rules)
        result.stage = "deterministic+llm"
        result.llm_used = True
        result.llm_latency_s = out.latency_s
        result.llm_usage = out.usage
        result.llm_raw_text = out.raw_text
        if out.text is not None and not out.fell_back:
            # Post-polish: a model happily re-introduces the very artefacts
            # Stage 1 removed (observed: DeepSeek put em-dashes back). Stage 1
            # is deterministic, invariant-preserving and idempotent, so running
            # it once more over the accepted rewrite is free and safe.
            polished, pctx, _ = _run_stage1(out.text, level, seed, enabled, rules, markdown)
            result.text = polished
            for k, v in pctx.counts.items():
                result.rule_counts[k] = result.rule_counts.get(k, 0) + v
            result.changes.extend(c.__dict__ for c in pctx.changes)
            result.rule_counts = dict(sorted(result.rule_counts.items()))
            result.metrics_llm = _metrics.analyse(polished, markdown=markdown)
        else:
            result.llm_fell_back = True
            result.llm_fallback_reason = out.reason
            result.metrics_llm = after  # final == stage1
    return result


def analyse(text: str):
    return _metrics.analyse(text)


# ---------------------------------------------------------------------------
# Env-driven stage selection. The deterministic ``level`` (light/standard/
# heavy) is the aggressiveness of Stage 1; the STAGE selector below is a
# separate axis — whether Stage 2 (LLM) runs at all — controlled by an env
# flag so it is off by default and the flag-off path is a proven identity.
# ---------------------------------------------------------------------------

STAGE_OFF = "off"
STAGE_DETERMINISTIC = "deterministic"
STAGE_LLM = "deterministic+llm"
_STAGE_ENV = "AANYA_HUMANISE"


def resolve_stage(value: str | None = None) -> str:
    raw = (value if value is not None else os.environ.get(_STAGE_ENV, STAGE_DETERMINISTIC)).strip().lower()
    if raw in ("off", "none", "disabled", "0"):
        return STAGE_OFF
    if raw in ("llm", "deterministic+llm", "det+llm", "stage2", "2"):
        return STAGE_LLM
    return STAGE_DETERMINISTIC


def process(text: str, level: str = "standard", seed: int = 0, markdown: bool = True,
            stage: str | None = None, *, rules: dict | None = None) -> RewriteResult:
    """Apply the configured stage to ``text``.

    ``stage`` (or the ``AANYA_HUMANISE`` env flag when ``stage`` is None):
      off            — identity. The text is returned byte-for-byte; no rule
                       and no model runs. This is the proven flag-off path.
      deterministic  — Stage 1 only (the default).
      deterministic+llm — Stage 1, then the optional LLM rewrite built from the
                       environment (``AANYA_HUMANISE_LLM`` etc.), verified
                       mechanically, failing open to the Stage-1 text.

    ``rules`` must be the full rules.json dict (top-level family data keys like
    ``openers``, ``typography``, … plus the ``rules`` floors map). Passing a
    level-filtered profile that only has floor specs causes KeyError in rule
    families that read their data tables (e.g. ``openers``).
    """
    chosen = resolve_stage(stage)
    if chosen == STAGE_OFF:
        m = _metrics.analyse(text, markdown=markdown)
        return RewriteResult(text=text, metrics_before=m, metrics_after=m,
                             rule_counts={}, changes=[], stage=STAGE_OFF,
                             deterministic_text=text)
    llm_cfg = None
    if chosen == STAGE_LLM:
        from .llm import config_from_env
        llm_cfg = config_from_env()
        llm_cfg.enabled = True  # the stage selector turned it on explicitly
    return humanise(text, level=level, seed=seed, markdown=markdown, llm=llm_cfg,
                    rules=rules)

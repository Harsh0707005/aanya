"""humanise — deterministic (+ optional, verified LLM) de-LLM post-processor.

Public API (stable):

    humanise(text, level="standard", seed=0, markdown=True) -> RewriteResult
    analyse(text) -> Metrics
    process(text, level, seed, markdown, stage=None) -> RewriteResult
        stage: "off" (identity) | "deterministic" | "deterministic+llm";
        None reads the AANYA_HUMANISE env flag (default deterministic).

``humanise`` is pure for a given (text, level, seed, markdown): no globals,
no clock, no locale, no filesystem beyond the bundled rules.json, no env
reads, no reliance on hash(). Stage 2 only ever runs when an ``llm`` config
is passed explicitly or ``process`` is asked for the llm stage.

Nothing here is referenced from the normal reply/turn pipeline; the registered
tool (orchestrator/tools/humanise.py) is the only caller besides the CLI.
See docs/humanise.md.
"""

from .pipeline import (  # noqa: F401
    humanise,
    analyse,
    process,
    resolve_stage,
    RewriteResult,
    STAGE_OFF,
    STAGE_DETERMINISTIC,
    STAGE_LLM,
)
from .changes import Change  # noqa: F401
from .metrics import Metrics  # noqa: F401
from .llm import LLMConfig  # noqa: F401

__all__ = [
    "humanise", "analyse", "process", "resolve_stage", "RewriteResult", "Change", "Metrics",
    "LLMConfig", "STAGE_OFF", "STAGE_DETERMINISTIC", "STAGE_LLM",
]

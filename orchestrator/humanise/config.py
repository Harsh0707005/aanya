"""Rule data loading for the humanise package.

All tunable data (lexicon, transition lists, templates, caps, level floors)
lives in ``rules.json`` next to this file so it can be edited by hand without
touching code. ``load_rules()`` reads it once per process (an immutable
package data file — not user state, not an env read); ``humanise()`` also
accepts an explicit ``rules`` dict so callers and tests can swap the data in
without any filesystem access at all.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

LEVELS = ("light", "standard", "heavy")

_RULES_PATH = Path(__file__).with_name("rules.json")


@lru_cache(maxsize=1)
def load_rules() -> dict:
    with _RULES_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def level_index(level: str) -> int:
    if level not in LEVELS:
        raise ValueError(f"unknown level {level!r}; expected one of {', '.join(LEVELS)}")
    return LEVELS.index(level)


def rule_enabled(rules: dict, name: str, level: str, enabled: set[str] | None) -> bool:
    """A rule fires when the level is at or above its floor, unless the caller
    passed an explicit ``enabled`` set (used by tests to switch rules off)."""
    if enabled is not None and name not in enabled:
        return False
    spec = rules["rules"].get(name)
    if spec is None:
        return False
    return level_index(level) >= level_index(spec.get("floor", "heavy"))


def rule_param(rules: dict, name: str, key: str, default=None):
    return rules["rules"].get(name, {}).get(key, default)

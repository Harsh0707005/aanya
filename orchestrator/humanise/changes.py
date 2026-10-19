"""The Change record, in its own module so rule families can import it
without a circular dependency on the pipeline."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Change:
    rule: str
    offset: int
    before: str
    after: str
    reason: str

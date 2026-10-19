"""Deterministic rule families for the humanise Stage 1 pass.

Each family is a pure function ``apply(blocks, ctx) -> list[Change]`` that
mutates the Block list in place (or returns a new one) and records what it
did. A family only ever runs when ``ctx.enabled(name)`` is true (level floor
+ any explicit test override), and respects its per-1000-words cap from the
rule data. No family invents content: every substitution and deletion traces
to an entry in rules.json.
"""

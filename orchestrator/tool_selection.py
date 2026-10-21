"""Decide which tools get their FULL schema sent, and which are announced by
name and description only.

Every tool is always visible: the model sees all names and descriptions
whatever happens here, so the set of tools it can choose from never changes.
What varies is whether the parameter schema comes with it, or has to be
fetched with get_tool_schema first — which costs a whole extra provider round
trip mid-request.

So this is a budget problem, not a visibility one. Sending every parameter
schema costs ~53k characters; sending none costs an extra round trip whenever
the model can't guess a tool's arguments. Measured on a real request that
needed a non-guessable tool: 3 provider calls with everything locked, 2 with
the schema already present.

Which tools to spend the budget on is scored from three independent signals,
none of them naming a specific tool:

  1. RECENT USE — what this user actually calls, decayed so last week counts
     for more than last month. Usage is heavily skewed in practice, so a
     handful of tools covers most requests.
  2. QUERY RELEVANCE — lexical match between the request and each tool's own
     name and description, weighted by how distinctive each term is across the
     tool set (a word appearing in half the descriptions says nothing; one
     appearing in a single description is a strong pointer).
  3. NO HISTORY YET — a tool that has never been called cannot be ranked by
     use at all, so it gets a small nudge rather than being permanently
     invisible to signal 1.

Getting the selection wrong is cheap BY DESIGN: a tool that should have been
picked and wasn't simply behaves the way everything behaves today — the model
calls get_tool_schema and continues. So this can save a round trip but never
costs correctness, which is why it is scored heuristically rather than by
asking a model.
"""

import math
import re
import threading
import time

_TOKEN = re.compile(r"[a-z0-9]+")

# Words too common to carry a signal. Kept deliberately short: the IDF weighting
# below already suppresses terms that appear across many tools, so this only has
# to catch the ones that appear in the QUERY.
_STOPWORDS = frozenset(
    "the a an and or of to in on for with my me i you is are was were do does "
    "did can could would should how what which when where why get set please "
    "it its this that these those from by at as be been have has had if then "
    "there here all any some new now just about into over under again".split()
)

# How many tools may carry a full schema at once. Chosen from measurement: the
# top few tools cover the large majority of real calls, while the prompt cost
# of the extra schemas is far below the noise floor of a provider call.
_BUDGET = 6

# A tool has to clear this to be worth a schema. Keeps a request that matches
# nothing from spending the whole budget on the least-irrelevant candidates.
_MIN_SCORE = 0.30

# A query term matching the tool's NAME counts this much more than one matching
# its description. Names are chosen to say what the tool is; descriptions
# contain examples and caveats that collide by accident.
_NAME_WEIGHT = 3.0

# Raw relevance that counts as a "full" match, used to scale scores onto 0..1.
# Roughly one distinctive term hitting a tool's NAME. Anything weaker — a
# single incidental word shared with a description — lands well below and has
# to compete with the usage signal on merit instead of being auto-normalised
# to the top.
_RELEVANCE_FULL_SCALE = 4.0

# Usage is read from Postgres, and this runs on the critical path of every
# request, so it's cached briefly rather than queried each time.
_CACHE_SECONDS = 120.0
_lock = threading.Lock()
_cached: dict[str, tuple[float, dict]] = {}  # per user: weights reflect that user's own tool use


def _terms(text: str) -> list[str]:
    return _TOKEN.findall((text or "").lower())


def _usage_weights() -> dict:
    """Recency-weighted call counts, cached. Never raises."""
    from . import user_scope

    uid = str(user_scope.effective_user_id())
    with _lock:
        stamp, value = _cached.get(uid, (0.0, {}))
        if value and time.monotonic() - stamp < _CACHE_SECONDS:
            return value
    try:
        from .memory import store

        weights = store.tool_usage_weights()
    except Exception:
        weights = {}
    with _lock:
        if len(_cached) > 512:
            _cached.clear()
        _cached[uid] = (time.monotonic(), weights)
    return weights


_stable_top: dict[int, set] = {}


def stable_usage_top(n: int) -> set[str]:
    """The n most-used tools, computed ONCE per process (not re-read every
    120 s like the lightweight selector) so the core tool list — and with it
    the cached prompt prefix — does not drift between turns. Empty when usage
    is unavailable."""
    if n <= 0:
        return set()
    hit = _stable_top.get(n)
    if hit is not None:
        return hit
    try:
        weights = _usage_weights() or {}
        top = {k for k, _ in sorted(weights.items(), key=lambda kv: -kv[1])[:n]}
    except Exception:
        top = set()
    _stable_top[n] = top
    return top


def reset_cache() -> None:
    _stable_top.clear()
    """Drop the cached usage weights (tests, and after a tool is built)."""
    with _lock:
        _cached.clear()


def _relevance_scores(query: str, schemas: list[dict]) -> dict:
    """Lexical match between the request and each tool's name + description.

    Terms are weighted by inverse document frequency across the tool set, so a
    word that distinguishes one tool counts for much more than a word every
    description happens to use. This is why no tool name appears anywhere in
    this file — "trello" scores highly for a Trello request purely because it
    is rare among the other descriptions.
    """
    q = {t for t in _terms(query) if len(t) > 2 and t not in _STOPWORDS}
    if not q:
        return {}

    names = {s["name"]: set(_terms(s["name"])) for s in schemas}
    descs = {s["name"]: _terms(s.get("description", "")) for s in schemas}

    n = len(schemas) or 1
    df: dict = {}
    for key in names:
        for t in names[key] | set(descs[key]):
            df[t] = df.get(t, 0) + 1

    scores = {}
    for key in names:
        name_hit = q & names[key]
        desc_hit = q & set(descs[key])
        if not name_hit and not desc_hit:
            continue
        # log(n/df): a term in every tool contributes ~0, a unique term a lot.
        idf = lambda t: math.log(n / df[t])  # noqa: E731
        # A term in the tool's NAME is a far stronger pointer than one in its
        # prose. Descriptions carry worked examples — "every morning at 8 check
        # my email" lives in a scheduling tool's description — so matching on
        # description alone ranked the scheduler above the mail tools for a
        # question about mail.
        score = _NAME_WEIGHT * sum(idf(t) for t in name_hit)
        if desc_hit:
            # Damp long descriptions: more words means more chances to collide
            # by accident, which would otherwise reward verbosity.
            length_penalty = math.sqrt(max(1.0, len(descs[key]) / 40.0))
            score += sum(idf(t) for t in desc_hit) / length_penalty
        scores[key] = score
    return scores


def _normalize(scores: dict) -> dict:
    if not scores:
        return {}
    top = max(scores.values())
    if top <= 0:
        return {}
    return {k: v / top for k, v in scores.items()}


def _expand_families(chosen: set[str], families: dict | None) -> set[str]:
    """If any member of a family is in `chosen`, add every member of it.

    A family (Tool.family) is a set of tools designed to be used together —
    typically everything mounted from one MCP server. Selecting them one at a
    time is how a browser task ended up with schemas for click/snapshot/find
    (its most-used members) but EMPTY parameter lists for select_option,
    wait_for, file_upload, type and evaluate — and then guessed their
    parameters wrong 15 times in one run. Expansion is free (not charged to
    the budget) for the same reason `always` is: it isn't a relevance guess,
    it's structural.
    """
    if not families or not chosen:
        return chosen
    active = {families[n] for n in chosen if n in families}
    if not active:
        return chosen
    return chosen | {n for n, fam in families.items() if fam in active}


def select_full_schema_tools(
    query: str,
    schemas: list[dict],
    always: set[str] | None = None,
    budget: int = _BUDGET,
    families: dict | None = None,
) -> set[str]:
    """Names whose FULL parameter schema should be sent this turn.

    `always` is included unconditionally and does not consume budget — it
    carries the tools the mechanism itself needs, plus anything already
    unlocked earlier in this same run.

    `families` (tool name -> family name, from registry.families()) makes a
    declared family an all-or-nothing unit: if any member is chosen — by
    relevance, by usage, or because it is in `always` — the whole family is
    returned. See _expand_families for the incident this fixes.
    """
    always = set(always or set())
    candidates = [s for s in schemas if s["name"] not in always]
    if budget <= 0 or not candidates:
        return _expand_families(set(always), families)

    usage = _usage_weights()
    # Relevance is scaled against a FIXED reference, not against the best score
    # seen. Normalising by the observed maximum makes the least-bad candidate
    # look perfect: on a request matching nothing meaningfully, one incidental
    # word collision would score 1.0 and win a schema.
    relevance = {k: min(1.0, v / _RELEVANCE_FULL_SCALE)
                 for k, v in _relevance_scores(query, candidates).items()}
    used = _normalize({s["name"]: usage.get(s["name"], 0.0) for s in candidates})

    scored = {}
    for s in candidates:
        name = s["name"]
        score = 1.0 * relevance.get(name, 0.0) + 0.8 * used.get(name, 0.0)
        if name not in usage:
            # Never called, so it cannot be ranked by use at all. Only a nudge:
            # an earlier version gave enough here to outrank tools the user
            # genuinely relies on, which filled the budget with tools that had
            # never been touched. A newly built tool doesn't actually need much
            # help — the request that prompted building it almost always names
            # what it does, so signal 2 already finds it.
            score += 0.1
        scored[name] = score

    # The budget is a CAP, not a quota. A request that matches nothing and
    # needs nothing should spend nothing — padding it out with whatever ranked
    # highest among the noise is how "what is 12 times 12" ended up shipping
    # six unrelated parameter schemas.
    ranked = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))
    chosen = {name for name, score in ranked[:budget] if score >= _MIN_SCORE}
    return _expand_families(chosen | always, families)

"""Async client for typesafe.ai's Jev API (https://api.typesafe.ai/v1/systemone).

Jev is NOT a chat model in this project's sense — it answers small, TYPED
judgment questions (a probability, a choice from a fixed set, or a level on
an ordered scale) about a piece of "state" in one parallel round trip. It
therefore does NOT implement `ModelProvider` (there is no free-text
`complete()` to give it — see `base.py`'s `ModelProvider.complete()`), but it
lives in the provider layer because, like every other provider adapter here,
it is a thin translation over one vendor's wire format that the rest of the
codebase should never touch directly.

WHY THE CONTRACT IS "NEVER RAISE, ALWAYS DEGRADE" — every intended caller of
this client (a stuck-task inspector, a task-review pass, a memory rerank, a
voice junk-filter) already has a slower, more expensive fallback that exists
and works today: `timeout_inspector.py` / `turn_limit_inspector.py` fail
CLOSED (treat inspector trouble as "stuck") for exactly the same reason this
client must never raise or block — a judgment call that can't be answered
confidently in a couple of seconds must never be allowed to jam the thing it
was only ever meant to speed up. So every failure mode (missing key, DNS/
connect error, timeout, non-200, malformed JSON, a missing answer, an answer
of the wrong shape for its question) collapses to the SAME thing: a
`JevResult` with `ok=False` and a human-readable `reason`. Nothing in this
module ever raises past its own boundary, and nothing here calls back into
`ModelProvider` or `core.run()` — this stage builds and measures only; it is
not wired into any live decision point.

WIRE FORMAT (confirmed against the real API, see
docs/jev-integration-stage1-report.md for the live-call evidence):
    POST https://api.typesafe.ai/v1/systemone
    Authorization: Bearer <key>
    Content-Type: application/json
    body: {"state": <str|obj|list>, "model": "jev-latest",
           "questions": {"<id>": <question>, ...}}
    response: {"model": "jev-1.13.0", "answers": {"<id>": <answer>, ...},
               "usage": {"input_tokens": N, "output_tokens": M}}

Async and non-blocking on purpose: the brain this would eventually feed is
FastAPI/asyncio (`orchestrator/server.py`), so a blocking call here would tie
up an event-loop turn for the whole 2-ish second timeout on every judgment.
Built on `httpx.AsyncClient`, which is already an installed dependency of
this project (pulled in transitively by both the `anthropic` and `openai`
SDKs) — no new third-party dependency was added for this.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Protocol, Union

import httpx

# ---------------------------------------------------------------------------
# Module constants
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://api.typesafe.ai/v1/systemone"
DEFAULT_MODEL = "jev-latest"

# Callers must never wait long on this — it exists to be an *optional*
# fast path in front of a slower, already-working LLM call, never a new
# thing to wait on. 2 seconds total (connect + response), matching the
# brief's stated default.
DEFAULT_TIMEOUT_SECONDS = 2.0

# Documented API limits (api reference, "Limits" section) — exposed as
# constants so a caller building `state` can size it sensibly rather than
# discovering the ceiling from a 422. Total request context is 64k tokens
# (state + the single longest question); state alone is capped at 32k.
MAX_REQUEST_TOKENS = 64_000
MAX_STATE_TOKENS = 32_000
MAX_CHOICE_OPTIONS = 255
MIN_SCORE_LEVELS = 2
MAX_SCORE_LEVELS = 10

# Same char/4 heuristic already used by memory/context_budget.py for a
# tokenizer-free size estimate — good enough for "will this plausibly fit",
# not meant to be exact.
_CHARS_PER_TOKEN_ESTIMATE = 4


def approx_tokens(value: Any) -> int:
    """Rough token-count estimate for a `state`/`instructions` payload, using
    the same chars/4 heuristic already used elsewhere in this project
    (memory/context_budget.py) — no tokenizer dependency, not exact, just
    enough to decide whether something is safely under MAX_STATE_TOKENS
    before spending a network round trip to find out via a 422."""
    if not isinstance(value, str):
        import json as _json

        try:
            value = _json.dumps(value, default=str)
        except (TypeError, ValueError):
            value = str(value)
    return max(1, len(value) // _CHARS_PER_TOKEN_ESTIMATE)


StateLike = Union[str, dict, list]


# ---------------------------------------------------------------------------
# Typed questions (request side)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NoulQuestion:
    """A yes/no-flavored probability question — the answer is a single float
    in [0, 1] ("noul"), not a hard boolean. `criteria` is optional per the API
    reference (a plain probability question needs none), but supplying
    {"true": "...", "false": "..."} sharpens what "true"/"false" mean here.
    """

    instructions: StateLike
    criteria: dict[str, str] | None = None

    def to_wire(self) -> dict:
        body: dict = {"type": "noul", "instructions": self.instructions}
        if self.criteria is not None:
            body["criteria"] = self.criteria
        return body


@dataclass(frozen=True)
class ChoiceQuestion:
    """A closed-set classification question. `criteria` is REQUIRED by the
    API — a mapping of option -> description (description may be None) —
    and capped at MAX_CHOICE_OPTIONS (255) options."""

    instructions: StateLike
    criteria: dict[str, str | None]

    def to_wire(self) -> dict:
        return {"type": "choice", "instructions": self.instructions, "criteria": self.criteria}


@dataclass(frozen=True)
class ScoreQuestion:
    """An ordered-scale question (e.g. severity, calmness). `criteria` is a
    REQUIRED, ordered list of level names/descriptions, 2..10 entries
    (MIN_SCORE_LEVELS..MAX_SCORE_LEVELS) — index 0 is the low end."""

    instructions: StateLike
    criteria: list[str]

    def to_wire(self) -> dict:
        return {"type": "score", "instructions": self.instructions, "criteria": self.criteria}


Question = Union[NoulQuestion, ChoiceQuestion, ScoreQuestion]

_EXPECTED_TYPE = {NoulQuestion: "noul", ChoiceQuestion: "choice", ScoreQuestion: "score"}


# ---------------------------------------------------------------------------
# Typed answers + the overall result (response side)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JevAnswer:
    """One normalized answer, shaped according to its question's `type`.

    Only the fields relevant to `type` are populated; the rest stay None.
    `raw` keeps the exact answer object the API returned, for callers/tests
    that want it verbatim.
    """

    type: str  # "noul" | "choice" | "score"
    raw: dict
    noul: float | None = None
    choice: str | None = None
    score: float | None = None
    confidence: float | None = None  # choice/score only; noul has none
    probabilities: dict[str, float] | None = None
    legend: dict[str, str] | None = None

    @property
    def effective_confidence(self) -> float:
        """A single 0..1 "how sure was Jev" figure regardless of question
        type, so a caller can apply one "only act if confident" threshold
        without special-casing noul vs choice/score. `choice`/`score`
        already carry an explicit `confidence`; a `noul` answer has none —
        it IS a probability — so distance from the maximally-uncertain
        midpoint (0.5) stands in for confidence there (0.99 or 0.01 is a
        confident answer; 0.5 is a shrug)."""
        if self.confidence is not None:
            return self.confidence
        if self.noul is not None:
            return abs(self.noul - 0.5) * 2.0
        return 0.0


@dataclass(frozen=True)
class JevResult:
    """The ONLY thing a caller of `JevClient.ask()` ever sees.

    `ok=False` covers EVERY failure mode (see the module docstring) — a
    caller must be able to write `if not result.ok: fall back to the
    existing path` and never need a try/except around this client. `reason`
    is a short, human-readable explanation (safe to log — never contains the
    API key). `latency_seconds` and `input_tokens`/`output_tokens` are
    populated whenever measurable (even some failures, e.g. a non-200
    response, still measure real latency) so a caller/harness can report
    cost without re-deriving timing itself.
    """

    ok: bool
    reason: str = ""
    answers: dict[str, JevAnswer] = field(default_factory=dict)
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    latency_seconds: float = 0.0
    raw: dict | None = None

    def get(self, question_id: str) -> JevAnswer | None:
        return self.answers.get(question_id)


def _reason_for_status(status_code: int, body_preview: str) -> str:
    known = {
        401: "unauthorized (401) — invalid or missing API key",
        422: "request rejected by validation (422)",
        429: "rate limited (429)",
        529: "overloaded (529)",
    }
    prefix = known.get(status_code, f"HTTP {status_code}")
    return f"{prefix}: {body_preview}" if body_preview else prefix


def _parse_answer(raw: Any, expected_type: str) -> JevAnswer | None:
    """Return a normalized JevAnswer, or None if `raw` doesn't match the
    shape the API reference documents for `expected_type` — the caller turns
    a None here into a whole-result failure (never a partially-trusted
    answer)."""
    if not isinstance(raw, dict):
        return None
    atype = raw.get("type")
    if atype != expected_type:
        return None

    if atype == "noul":
        val = raw.get("noul")
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            return None
        return JevAnswer(type="noul", raw=raw, noul=float(val))

    if atype == "choice":
        choice = raw.get("choice")
        if not isinstance(choice, str):
            return None
        return JevAnswer(
            type="choice",
            raw=raw,
            choice=choice,
            confidence=_optional_float(raw.get("confidence")),
            probabilities=_optional_dict(raw.get("probabilities")),
        )

    if atype == "score":
        score = raw.get("score")
        if not isinstance(score, (int, float)) or isinstance(score, bool):
            return None
        return JevAnswer(
            type="score",
            raw=raw,
            score=float(score),
            confidence=_optional_float(raw.get("confidence")),
            probabilities=_optional_dict(raw.get("probabilities")),
            legend=_optional_dict(raw.get("legend")),
        )

    return None


def _optional_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _optional_dict(value: Any) -> dict | None:
    return value if isinstance(value, dict) else None


class Transport(Protocol):
    """The only shape this client needs from an HTTP client — matches
    `httpx.AsyncClient.post`'s signature closely enough that a real
    `httpx.AsyncClient` instance satisfies this Protocol directly, and a
    test fixture only needs to implement this one async method."""

    async def post(
        self, url: str, *, headers: dict, json: dict, timeout: float
    ) -> httpx.Response: ...


class JevClient:
    """Typed, async, fail-soft client for the Jev `/v1/systemone` endpoint.

    Ask several typed questions about one piece of `state` in a SINGLE
    request — that parallelism (many judgments, one round trip) is the whole
    reason to use this over N separate LLM calls. Every failure mode
    degrades to `JevResult(ok=False, ...)`; nothing here raises past this
    class's boundary (see the module docstring for why).
    """

    def __init__(
        self,
        api_key: str | None = None,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        transport: Transport | None = None,
    ) -> None:
        # Read from the environment, never hardcoded. This repo stores the
        # key as JEV_API_KEY; the official SDKs read TYPESAFE_API_KEY — try
        # ours first, then the upstream name, so either .env convention works.
        if api_key is not None:
            self._api_key = api_key
        else:
            self._api_key = os.environ.get("JEV_API_KEY") or os.environ.get("TYPESAFE_API_KEY")
        self._model = model
        self._base_url = base_url
        self._timeout = timeout_seconds
        # Injected for tests (see Transport above); real callers leave this
        # None and a fresh httpx.AsyncClient is opened per call — this class
        # is not meant to be long-lived/pooled, calls are rare and short.
        self._transport = transport

    @property
    def available(self) -> bool:
        """Whether a real request could even be attempted — no network
        access needed to check this, so a caller can skip straight to its
        fallback path without paying for a doomed request."""
        return bool(self._api_key)

    async def ask(
        self,
        state: StateLike,
        questions: dict[str, Question],
        *,
        timeout_seconds: float | None = None,
    ) -> JevResult:
        """Ask every question in `questions` about `state` in one request.

        `questions` maps a caller-chosen id -> Question; the same ids come
        back in `JevResult.answers`. Never raises — see the module docstring.
        """
        if not questions:
            return JevResult(ok=False, reason="no questions given")
        if not self._api_key:
            return JevResult(ok=False, reason="missing API key (set JEV_API_KEY or TYPESAFE_API_KEY)")

        body = {
            "state": state,
            "model": self._model,
            "questions": {qid: q.to_wire() for qid, q in questions.items()},
        }
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        timeout = self._timeout if timeout_seconds is None else timeout_seconds

        start = time.monotonic()
        try:
            response = await self._post(body, headers, timeout)
        except httpx.TimeoutException:
            return JevResult(
                ok=False,
                reason=f"timed out after {timeout:.1f}s",
                latency_seconds=time.monotonic() - start,
            )
        except httpx.HTTPError as exc:
            # Covers connect errors, DNS failures, etc. — anything else that
            # isn't a clean HTTP response with a status code.
            return JevResult(
                ok=False,
                reason=f"connection error: {exc}",
                latency_seconds=time.monotonic() - start,
            )
        latency = time.monotonic() - start

        if response.status_code != 200:
            preview = (response.text or "")[:300]
            return JevResult(
                ok=False,
                reason=_reason_for_status(response.status_code, preview),
                latency_seconds=latency,
            )

        try:
            data = response.json()
        except ValueError:
            return JevResult(ok=False, reason="malformed JSON response body", latency_seconds=latency)
        if not isinstance(data, dict):
            return JevResult(ok=False, reason="response body is not a JSON object", latency_seconds=latency, raw=None)

        raw_answers = data.get("answers")
        if not isinstance(raw_answers, dict):
            return JevResult(ok=False, reason="response missing 'answers' object", latency_seconds=latency, raw=data)

        answers: dict[str, JevAnswer] = {}
        for qid, question in questions.items():
            expected_type = _EXPECTED_TYPE[type(question)]
            raw_answer = raw_answers.get(qid)
            if raw_answer is None:
                return JevResult(
                    ok=False,
                    reason=f"response has no answer for question '{qid}'",
                    latency_seconds=latency,
                    raw=data,
                )
            parsed = _parse_answer(raw_answer, expected_type)
            if parsed is None:
                return JevResult(
                    ok=False,
                    reason=(
                        f"answer for '{qid}' is malformed or not of the expected "
                        f"type '{expected_type}'"
                    ),
                    latency_seconds=latency,
                    raw=data,
                )
            answers[qid] = parsed

        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return JevResult(
            ok=True,
            answers=answers,
            model=str(data.get("model") or ""),
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            latency_seconds=latency,
            raw=data,
        )

    async def ask_one(
        self,
        state: StateLike,
        question: Question,
        *,
        question_id: str = "answer",
        timeout_seconds: float | None = None,
    ) -> JevResult:
        """Convenience for the common single-question case — same contract
        as `ask()`, just one question under a fixed id (`.get("answer")`)."""
        return await self.ask(state, {question_id: question}, timeout_seconds=timeout_seconds)

    async def _post(self, body: dict, headers: dict, timeout: float) -> httpx.Response:
        if self._transport is not None:
            return await self._transport.post(self._base_url, headers=headers, json=body, timeout=timeout)
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.post(self._base_url, headers=headers, json=body, timeout=timeout)

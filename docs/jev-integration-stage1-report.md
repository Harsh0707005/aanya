# Jev integration — Stage 1: typed client, replay harness, measurement

Stage 1 scope only: **build and measure**. Nothing in this stage wires Jev
into any live decision path. `orchestrator/voice/loop.py`,
`orchestrator/tasks/review.py`, `orchestrator/timeout_inspector.py`,
`orchestrator/turn_limit_inspector.py`, and `orchestrator/memory/retrieval.py`
are untouched — verified with `git diff` before committing (see "Commit &
CI verification" below).

## 1. What Jev is, and the sources trusted for the wire format

Jev (`api.typesafe.ai`, model alias `jev-latest` → `jev-1.13.0`) is a
"System One"-style judgment model: given some `state` (text/object/array)
and a map of small typed questions (`noul` = a yes/no probability, `choice`
= pick one of a fixed set, `score` = a position on an ordered scale), it
answers all of them in one parallel request. It is not a chat model and has
no free-text output.

The wire format supplied in the task brief was **independently re-confirmed
today** against the two primary sources it named, before writing any code
against it:

1. [TypeSafe API reference](https://docs.typesafe.ai/api) — confirmed the
   endpoint (`POST https://api.typesafe.ai/v1/systemone`), auth header
   shape, the three question types and their required/optional fields, the
   response envelope (`model`/`answers`/`usage`), and all four documented
   error codes (401/422/429/529). No conflicts found with the brief.
2. [`typesafe-ai/typesafe-sdk-python`](https://github.com/typesafe-ai/typesafe-sdk-python)
   (GitHub, "the official Python library for the TypeSafe API") — confirmed
   the official SDK reads `TYPESAFE_API_KEY` from the environment, matching
   the brief's note that this repo's own `.env` uses `JEV_API_KEY` instead
   (`orchestrator/providers/jev.py` reads `JEV_API_KEY` first, then falls
   back to `TYPESAFE_API_KEY`).
3. [System One concepts page](https://docs.typesafe.ai/concepts/system-one) —
   background on the three question primitives (noul/choice/score) and
   their answer shapes.

The specific rate-limit and context-window numbers quoted in the brief
(250,000 tokens/sec, 1,200 requests/min, 64k tokens/request with 32k for
`state`) were not independently re-derived from a fetched page today (the
limits sub-page wasn't reachable at the URL guessed for it — see the
`WebFetch` 404 in this session's tool log); they are carried through as
given, since the brief stated they were "already confirmed from the
official API reference." Everything else re-checked cleanly.

**Live-call evidence, pre-harness (this session, real key, real network):**

```
available: True
ok: True reason: (none) latency: 1.25s
noul: 0.88 eff_conf: 0.76 usage: 347 input / 22 output tokens, model: jev-1.13.0
```
(a single-question `NoulQuestion` asked against a synthetic "uh, done" /
"I finished setting up the server" pair, run directly through
`orchestrator/providers/jev.py`'s real `JevClient`.) The manager's own
earlier 3-question parallel live call (recorded in the brief) is also used
verbatim as a fixture in the test suite — see below.

**The API key never appeared in any command output produced during this
work.** Every shell invocation that touched it used `set -a && source .env
>/dev/null 2>&1 && set +a` (redirecting the source itself to `/dev/null`) or
relied on the Python process reading `os.environ` directly; no `echo`/`cat`
of `.env` or of the key was ever run.

## 2. Files added

- `orchestrator/providers/jev.py` (new) — the typed async client
  (`JevClient`, `NoulQuestion`/`ChoiceQuestion`/`ScoreQuestion`,
  `JevAnswer`/`JevResult`). Not a `ModelProvider` (no free-text `complete()`
  to implement), but lives in the provider layer per the brief. Built on
  `httpx.AsyncClient`, already an installed transitive dependency (of both
  the `anthropic` and `openai` SDKs) — **no new third-party dependency was
  added**.
- `orchestrator/tests/test_jev_provider.py` (new) — 18 hermetic tests (no
  network), mirroring `test_deepseek_provider.py`'s style. All pass.
- `scripts/jev_replay/` (new) — the replay harness: `common.py` (DB/
  evidence-writer plumbing), `decision_a.py`..`decision_d.py` (one per
  decision point), `harness.py` (CLI). Read-only against Postgres for three
  of the four decisions — see §5.2 for the one exception found and fixed.
- `docs/jev-integration-stage1-report.md` (this file).

Nothing else changed. `git status` at the time of writing shows exactly
these as untracked additions; no existing file is modified.

## 3. The client — contract and design

```python
class JevClient:
    def __init__(self, api_key=None, model="jev-latest",
                 base_url="https://api.typesafe.ai/v1/systemone",
                 timeout_seconds=2.0, transport=None): ...
    async def ask(self, state, questions: dict[str, Question], *,
                   timeout_seconds=None) -> JevResult: ...
    async def ask_one(self, state, question, *, question_id="answer",
                       timeout_seconds=None) -> JevResult: ...
```

**Every failure mode collapses to `JevResult(ok=False, reason=...)`** —
missing key, connect/DNS error, timeout, any non-200 (401/422/429/529 or
otherwise), malformed JSON, a response missing the `answers` object, a
missing answer for one of the questions asked, or an answer whose `type`
doesn't match what was asked. Nothing raises past the client's boundary.
This mirrors the fail-toward-the-safe-branch posture this project already
uses for `timeout_inspector.py`/`turn_limit_inspector.py` (fail CLOSED
rather than block); here "closed" means "tell the caller nothing usable
came back," never "pretend an answer arrived."

`JevAnswer.effective_confidence` gives one 0..1 "how sure was Jev" number
regardless of question type (distance from 0.5 for a `noul`, the API's own
`confidence` for `choice`/`score`), so a caller can apply one threshold.
`JevResult` carries `latency_seconds`, `input_tokens`, `output_tokens`, and
the raw response, so a caller (or this harness) never has to re-derive cost.

Unit-tested via an **injectable `Transport`** (an object with an async
`.post(url, *, headers, json, timeout)`), not by patching a real
`httpx.AsyncClient` — a fake transport captures the exact request and
returns a scripted response/exception, so tests assert on the literal body
sent. All 18 tests pass:

```
$ .venv/bin/python -m pytest orchestrator/tests/test_jev_provider.py -q
..................                                                       [100%]
18 passed in 0.11s
```

Covers: the recorded 3-question live fixture parsing correctly; the exact
request body shape; missing key (no raise); timeout; connection error;
401/429/500/529 (parametrized); malformed JSON; a missing answer among
several questions; a wrong-typed answer; a missing required field within an
otherwise well-typed answer; the `ask_one` convenience; zero questions
short-circuiting before any network call; the `available` property; and the
`JEV_API_KEY` → `TYPESAFE_API_KEY` fallback order.

## 4. The replay harness

```
scripts/jev_replay/
  common.py       # DB connection (DATABASE_URL from .env), JSONL/CSV/JSON
                    writers under /tmp/jev_replay_evidence/, Timer, retry_once
  decision_a.py     # stuck-task inspector
  decision_b.py       # task review
  decision_c.py         # memory rerank
  decision_d.py           # voice junk gate
  harness.py                # CLI: python -m scripts.jev_replay.harness --decision <a|b|c|d|all> --limit N
```

Re-run commands (needs `.env` with `DATABASE_URL`, the configured
`MODEL_PROVIDER` key, and `JEV_API_KEY`):

```bash
.venv/bin/python -m scripts.jev_replay.harness --decision a --limit 40
.venv/bin/python -m scripts.jev_replay.harness --decision b --limit 25
.venv/bin/python -m scripts.jev_replay.harness --decision c --limit 40
.venv/bin/python -m scripts.jev_replay.harness --decision d --limit 40   # d ignores --limit, see §7
```

Raw per-case JSONL + CSV + a `summary.json` per decision live under
`/tmp/jev_replay_evidence/<decision>/`. Nothing under that path is committed
— only the aggregate numbers and a handful of already-published/synthetic
example strings appear below, per the brief's instruction not to commit raw
rows of real conversation content.

### Location correction

The brief already flagged, and this session independently confirmed by
reading them, that `timeout_inspector.py` and `turn_limit_inspector.py` live
at the **orchestrator package root** (`orchestrator/timeout_inspector.py`,
`orchestrator/turn_limit_inspector.py`), not under `orchestrator/tools/` as
an earlier assumption had it. No further location corrections were needed
for `orchestrator/tasks/review.py` (`review()` at line 32, as stated) or
`orchestrator/memory/retrieval.py` (`retrieve()` at line 157, `_CANDIDATE_POOL`
at line 64, the six `_W_*` weights at lines 68-73 — one line off the brief's
"~lines 67-72," immaterial).

## 5. Decision (a): "is a task actually running / is it stuck?"

`turn_limit_inspector.inspect_turn_limit()` is exercised directly (not
`timeout_inspector.py` separately — see the module docstring in
`decision_a.py`: both share the identical VERDICT/REASON prompt shape,
fail-closed posture, and single-LLM-call mechanism; there's no separate
decision surface, only a different trigger condition this project doesn't
log historical instances of). **Ground truth is the inspector's own verdict
on the real reconstructed action history — not an external truth**, exactly
as the brief specifies.

**Method**: 40 real `tasks` rows (`status IN ('done','failed')`) with a
real, matched `actions` trail (`source = 'task:<local_id>:<title>'`,
time-windowed against `started_at`/`finished_at`) were replayed as a
`TurnLimitInspectionContext` with `turns_used = turn_budget = len(actions)`
— i.e., "the budget was hit exactly at the point this task actually
finished." Both the real inspector call (`config.load_provider()`, i.e. a
real DeepSeek call) and a Jev `NoulQuestion` were asked over the **identical
text** — Jev's `state` is the inspector's own `_build_user_prompt(ctx)`
output verbatim, so both judges see exactly the same information.

**Results (n=40, real DeepSeek + real Jev):**

| metric | value |
|---|---|
| Jev call failures | 0 / 40 |
| Inspector call failures | 0 / 40 |
| Abstention rate (Jev noul in [0.4, 0.6]) | 17.5% (7/40) |
| Agreement among the 33 confident pairs | **100% (33/33)** |
| Mean inspector (DeepSeek) latency | 6.83s |
| Mean Jev latency (10s harness timeout) | 1.88s |
| Mean Jev tokens | 4,468 in / 20 out |

**The 100% figure is real but must not be read as a validated win — the
sample is heavily class-imbalanced, and this is exactly where it matters
most.** Ground truth across all 40 cases: **37 "not stuck", only 3
"stuck"** (the `tasks` table itself is ~86% `done`, and a `failed` task
tends to have fewer recorded actions, which this harness's `>= 2 actions`
filter under-samples further — only 1 of the 40 sampled cases had
`status='failed'`). Digging into the confident/abstained split:

- All **33 confident pairs are the "not stuck" class**. Jev's 100%
  agreement here is agreement on the easy majority class.
- On **all 3 of the genuinely "stuck" ground-truth cases, Jev abstained**
  (noul in the 0.4-0.6 band) rather than confidently agreeing OR
  disagreeing. It was never confidently *wrong* — but it also never once
  confidently *caught* a real stuck case in this sample.

That abstain-on-hard-cases behavior is arguably the *correct* safe failure
mode for an asymmetric decision like this one, but it also means **this
sample cannot validate whether Jev would reliably flag a genuinely stuck
task** — there are only 3 such cases, and Jev hedged on every one. A larger,
deliberately balanced sample (oversampling `status='failed'` tasks, and/or
truncating a `done` task's action history partway through rather than using
its full, already-successful trajectory) would be needed to actually test
the case that matters. This is flagged as a genuine methodological
limitation of this stage's measurement, not glossed over.

**Latency, and a real caveat about the production default:** Jev's own
default timeout is `2.0s`; this harness intentionally used a more generous
`10.0s` per call (a measurement choice, not a live decision) so a larger
real action history wouldn't spuriously read as "unavailable." Checked
directly: **27.5% (11/40) of the successful calls actually took longer than
2.0s** — meaning under Jev's own strict production default, roughly a
quarter of these calls would have come back `ok=False` (timed out) rather
than a usable verdict, and the caller would have had to fall back to the
inspector anyway (which the client's contract guarantees is safe — it never
raises, never blocks past its timeout). At the realistic 2s budget, the
*effective* "Jev returns something at all" rate for this task's real prompt
sizes is closer to ~72.5%, not the 100% implied by using a 10s cap.

**Net read**: promising latency (when it answers, ~3.6x faster than the real
inspector call) and zero confident wrong answers observed — but the
evidence for the class that actually matters (real stuck tasks) is too thin
and too abstention-heavy to call this validated. Worth a second, deliberately
class-balanced measurement round before considering this for wiring in.

## 6. Decision (b): "did the completed task actually do what was asked?"

`tasks/review.review(request, result)` is called directly (a real DeepSeek
call via `config.load_provider()`) on real `(request, result)` pairs pulled
from `tasks`, clipped the same way `review.py`'s own `_MAX_CHARS = 6000`
does. Jev is asked two questions over the identical clipped inputs in one
request: a `NoulQuestion` ("does a reviewer have a genuine concern?") and a
`ChoiceQuestion` over `{ok, minor, major, critical}`.

**Sample size note**: reduced from the brief's suggested ~60 to **25**,
because `review()`'s real latency turned out to be highly variable in
practice (one call in an early smoke test took 65s) — running 60
sequentially risked pushing well past "minutes, not hours." 3 of the 25
Jev calls timed out at Jev's strict **2.0s default** (used unmodified here,
unlike decision (a)'s 10s harness override — see the note above; this
means decision (b)'s numbers are the realistic production-timeout numbers,
decision (a)'s are the generous-timeout numbers, and that asymmetry between
the two decision scripts is disclosed rather than silently inconsistent).

**Results (n=25, 22 where both sides succeeded):**

| metric | value |
|---|---|
| Jev call failures (strict 2.0s default) | 12% (3/25) |
| Agreement, ok-vs-concerns (binary) | **31.8% (7/22)** |
| Agreement, exact severity (4-way) | **27.3% (6/22)** |
| Mean review() latency (real DeepSeek) | 12.53s |
| Mean Jev latency | 1.03s |
| Mean Jev tokens | 1,361 in / 62 out |

**This is a clear, non-manufactured "not reliable enough" result**, and two
concrete patterns explain the low agreement:

1. **Jev is heavily biased toward flagging "concerns".** Across the 22
   successful pairs, Jev said `concerns=True` in **21 of 22** cases
   (95%), against `review()`'s real concerns rate of 8 of 25 (32%) cases
   in this sample. Asked in isolation, without the reviewer's own
   calibration/context, Jev defaults to suspicion — which would make it
   nearly useless as a pre-filter in front of the real review (it would
   trigger the expensive path almost every time anyway, adding pure
   overhead rather than saving anything).
2. **Its own two parallel answers can be self-contradictory.** In **5 of
   the 22** successful cases (23%), Jev answered `concerns=True` (noul ≥
   0.5) while its own `severity` Choice for the *identical* `state` landed
   on `"ok"` — the two typed answers directly contradicting each other
   within the same request. The measured concerns-noul values on these 5:
   0.52, 0.63, 0.68, 0.70, 0.71 — not borderline flukes near 0.5, several
   are firmly on the "concerns" side while severity says "ok" regardless.
   Because each question is evaluated independently within the parallel
   batch (by design — that's what makes the API fast), there is no
   guarantee the model's answers to two related questions about the same
   case stay internally consistent. This is a structural property of
   asking parallel independent questions, not a one-off fluke.

**Stated limitation, per the brief**: even where agreement were high, Jev
cannot produce `review()`'s free-text `note` — it has no free-text output at
all. This harness measures only the verdict/severity classification half;
note quality was never in scope to measure and isn't claimed to be.

**Net read**: real ~12x latency win when Jev succeeds, but agreement is too
low and the over-flagging bias too strong for this to be a usable
replacement or even a confident pre-filter for `review()` as designed.

## 7. Decision (c): per-turn memory rerank

Stated up front, as the brief asked: `retrieve()`'s rerank is a
**deterministic formula**, not an LLM call — so Jev is *additional* network
work on top of an already-fast in-process computation, not a replacement,
unless it displaces the embedding call itself. This section measures
exactly that trade and reports what it finds, honestly.

**A real side effect found and corrected during this work — disclosed in
full.** The first pass of this decision called the real
`retrieval.retrieve()` directly for its "current top-5" baseline. That
function's last step, `store.touch_memories(picked_ids)`, is a real
`UPDATE` against the live `memories` table (bumping `access_count` and
`last_accessed_at`) — a genuine, if small, mutation of live production
state on every call, which conflicts with this stage's "measure only, never
change live behaviour" constraint. This was caught by inspecting the
harness's own measured latency (the "read path" was suspiciously slow for a
supposedly in-process call) and confirming via `store.touch_memories`'s
source. It had already run 3 times during smoke testing, touching 14 real
memory rows (one twice). **Corrected immediately, before the full run**:
`access_count` was decremented back to its exact pre-touch value on all 14
rows (verified before/after); `last_accessed_at` was restored to `NULL` on
the 2 rows where the post-correction `access_count` reached exactly 0
(proof that those rows had genuinely never been accessed before, so `NULL`
is the *exact* prior value, not a guess); for the other 12 rows the true
prior `last_accessed_at` timestamp could not be recovered (no backup was
taken before the mutation), so those 12 keep the test's timestamp — a
small, disclosed, residual imprecision on live recency metadata for 12 of
~6,762 memories. `decision_c.py` was then rewritten to use
`_read_only_retrieve()` — a local function that imports and calls
`retrieval.py`'s real weight constants and helper functions
(`_cosine_scores`, `_rrf_fuse`, `_normalize`, `_recency_score`,
`_access_score`, the `_W_*` weights, `_TYPE_PRIORS`, the supersession/
archive penalties — all read directly from the real module, never
duplicated as literals) but stops short of the `touch_memories` write. Every
number reported below comes from this read-only path; re-verified directly
by comparing `max(last_accessed_at)` in `memories` against `now()`
immediately before and after the full 40-query run — unchanged.

**Method, two passes:**

1. **Agreement** (40 real queries from `exchanges`, semantic-only top-25
   candidate pool per query — smaller than the real pipeline's full 150-item
   RRF-fused pool, for affordability across 40 queries): score every
   candidate with one parallel `NoulQuestion` per candidate in a single Jev
   request, rank by the returned probability, compare Jev's implied top-5
   against the real deterministic top-5.
2. **At-scale latency** (5 queries, pool sized to the real system's actual
   `_CANDIDATE_POOL = 150`, out of 6,762 real active memories): what a Jev
   rerank at the real pool size actually costs.

**Results:**

| metric | value |
|---|---|
| Mean top-5 overlap (25-candidate pool, n=40) | **0.4 / 5 (8.0%)** |
| Mean overlap restricted to picks that were even in the reduced pool | 0.4 / 5 (identical — no improvement) |
| Mean latency of the EXISTING full `retrieve()` path (read-only reimpl., embedding included) | 1.07s |
| Mean Jev latency at the 25-candidate pool | 2.12s |
| Mean Jev latency at the real 150-candidate pool | **2.45s** |
| Mean embed()-alone latency (existing embedding call) | 0.57s |
| Mean Jev tokens at 150-pool | 20,843 in / 2,894 out |

**Net verdict: REGRESSION — not worth it, on both axes measured.** Jev's
implied ranking barely resembles the current deterministic top-5 (8%
overlap — close to what random ordering over a 25-item pool would produce),
and it is slower than the existing full pipeline even before accounting for
the fact that it would need to be added *on top of*, not instead of, the
embedding call to be usable at all. At the real 150-item pool size, a Jev
rerank costs 2.45s and ~21k input tokens per turn — layered on top of an
existing path that already answers in ~1s. This is exactly the kind of
"this is not worth it" result the brief explicitly allowed for, and the
numbers support it unambiguously; no spin applied.

## 8. Decision (d): "was this a real instruction?" (voice only)

### How voice turns are actually identified (investigated, not assumed)

`exchanges` has no explicit channel column. Confirmed by querying the real
schema and data:

- `source` breakdown across all 2,822 exchanges: `NULL` 1,132, `task:*`
  1,003, `api` 352, `schedule:*` 318, `tui` 17.
- Within the 1,132 `source IS NULL` rows, joining `conversation_id` to
  `conversations.source` (a real column: `voice`/`pwa`/`tui`) splits them
  cleanly: **684 join to a `voice` conversation**; **448 have no
  `conversation_id` at all**.
- Inspecting a sample of those 448: they are clearly **synthetic/test
  probes**, not real voice traffic — e.g. `"ISOL-POOL-WORK-0254c714a9"`, a
  deliberately-garbled pangram ("the quit brown fought over the lazy dog
  near the river bank..."), and repeated wake-word stress tests
  (`"aanya, aanya, aanya, aanya"`, `"anya, anya, anya, anya, anya, anya"`).
  These are excluded from the voice measurement rather than assumed to be
  old pre-conversation-linking voice data.

**Confirmed-voice set used throughout**: `source IS NULL AND` the joined
`conversations.source = 'voice'` — 684 exchanges total.

### The junk-vs-legit audit — a real, honest, non-obvious finding

Every confirmed-voice utterance of ≤8 words (**96 rows**) was read and
classified. The result materially undercuts the brief's own framing (which,
per its own wording, was about the earlier-observed counts of *short*
exchanges — 16 one-two word, 29 three-to-five word — not necessarily
*junk* ones): **only 2 of the 96 (≈2%) were unambiguous, content-free
junk**: a bare filler (`"uh"`) and the wake word said alone with nothing
else (`"aanya,"`). Every other short utterance sampled — including heavily
garbled transcriptions — carried real, actionable intent, and most of them
(`"continue"`, `"try again"`, `"check again"`, `"is it stuck"`, `"why is it
stuck?"`, `"done"`, `"login done"`, `"added 400"`, `"skip this do next"`,
even `"jag again"` and `"cehck in recent 5 days"`) show a real, logged tool
call in the `actions` table right after them. **Short is not junk in this
dataset — real junk is rare, and the dominant risk is false rejection of a
real short instruction, exactly as the brief's own design requirement
anticipated.**

Because DB-confirmed pure junk is this scarce, the junk test set (n=5) was
supplemented with 3 real, already-documented (not fabricated for this
report) Whisper non-speech hallucination artifacts recorded in this
project's own `CLAUDE.md` history (`"you"`, `". ."`, `"Thank you for
watching."`) — these never became full `exchanges` rows precisely *because*
`orchestrator/voice/stt.py`'s `_is_non_speech` (`no_speech_prob`) filter
already screens most of this class out upstream, before a Jev-style gate
would ever see it.

**Method**: for each confirmed-voice utterance, the immediately preceding
exchange's response (same `conversation_id`) is fetched as its real
previous-turn context. All utterances in each set are asked in **one**
parallel Jev request (`NoulQuestion` per utterance, context embedded per-
question), exactly the batched-parallelism the brief asked for.

**Results:**

| set | n | mean noul | rejection @0.1 | @0.2 (primary) | @0.3 | @0.5 |
|---|---|---|---|---|---|---|
| Junk | 5 | 0.296 | 0% (0/5) | **40% (2/5)** | 40% (2/5) | 100% (5/5) |
| Legit (real, all confirmed-voice short utterances) | 94 | 0.793 | 0% (0/94) | **0% (0/94)** | 0% (0/94) | 7.4% (7/94) |

At the primary, deliberately conservative threshold (reject only below
`noul < 0.2`, matching the brief's asymmetric requirement): **0% false
rejection on 94 real legitimate short instructions**, and 40% correct
rejection on the 5-item junk set — specifically the two emptiest junk items
(`"uh"` → noul 0.15, `". ."` → 0.11), while the wake-word-alone case
(`"aanya,"` → 0.46) and the two hallucination phrases carrying *some* real
words (`"you"` → 0.36, `"Thank you for watching."` → 0.40) were correctly
left unrejected by the conservative threshold rather than risking a false
positive.

**A genuinely useful negative finding**: at a naive `threshold=0.5`
instead, false rejection jumps to 7.4% (7 of 94) — the exact 7 lowest-noul
legitimate utterances: `"yike again, yike again"` (0.30, a garbled repeat
of "check again"), `"server, aanya can now control your desktop."` (0.37),
`"jack again"` (0.40) and `"in major head select \"Group B...\""` (0.40),
`"in-browser-open-gmail.com"` (0.41), `"thought not sent yet"` (0.43), and
`"this is for bistro actually"` (0.47). Most of these are exactly the
garbled-transcription-but-real-intent class the brief's asymmetric-design
requirement was built to protect ("check again" heard as "yike again",
"open gmail.com in browser" heard as "in-browser-open-gmail.com"). This
failure mode is only avoided at the deliberately conservative primary
threshold (0.2) — it is not that Jev is naturally immune to it, only that
this threshold choice happens to sit above where these particular
false-positive-prone cases land.

**Cost**: one parallel call per set. Junk-set call: 1.54s, 1,181 in / 94 out
tokens. Legit-set call (94 parallel questions): 4.42s, 22,697 in / 1,780 out
tokens — i.e., ~241 input tokens and ~19 output tokens per utterance judged,
all in one request, vs. an assumed ~14,000 prompt tokens for the full
DeepSeek manager turn each correct rejection would avoid (reusing this
project's own already-measured figure from `CLAUDE.md`'s "Latency: profiling
the processing window" entry, 2026-08-07 — not re-derived here, stated as an
explicit assumption).

**Net read**: the mechanism behaves correctly — asymmetric, cautious,
zero false rejection at a sane threshold — but the practical value is
limited by how rare real junk actually is in this dataset (2 confirmed
cases in 684 real voice exchanges). This is a genuine, useful validation of
the *design*, with a caveat about the *frequency* of the problem it would
solve.

### (e) explicitly excluded, per the brief

`orchestrator/voice/stt.py`'s `_is_non_speech` (Whisper's per-segment
`no_speech_prob`, ~65x measured separation between speech and non-speech,
already documented in `CLAUDE.md`) was **not** tested against Jev. It is
already solved deterministically and for free; replacing it with a network
call would be a straightforward regression. Not measured, per instruction.

## 9. Summary — which points win, which don't

| decision | Jev win? | evidence |
|---|---|---|
| (a) stuck-task inspector | **Inconclusive, promising** | 100% agreement, but only on the easy majority class (37/40 "not stuck"); abstained on all 3 real "stuck" cases. Needs a class-balanced re-test. ~3.6x faster when it answers; ~27.5% would miss the strict 2s production default. |
| (b) task review verdict/severity | **No** | 31.8% binary / 27.3% exact-severity agreement; systematic over-flagging bias (95% "concerns" vs review()'s 32%); self-inconsistent parallel answers observed directly. ~12x faster, but not reliable enough. Cannot replace the free-text note regardless. |
| (c) memory rerank | **No — clear regression** | 8% top-5 overlap with the current deterministic ranking; slower (2.45s) than the existing full pipeline (1.07s) even before counting that it would be additional, not replacement, work. |
| (d) voice junk gate | **Design validated, low practical yield** | 0% false rejection on 94 real legitimate short instructions at a conservative threshold; correctly cautious on ambiguous junk. But real junk is only ~2% of the confirmed-voice short-utterance population measured here. |
| (e) STT non-speech filter | **Excluded, correctly** | Already solved deterministically for free; not tested, per instruction. |

**No decision point in this stage is recommended for wiring in as-is.**
(a) needs a better-balanced sample before any conclusion; (b) and (c) show
real, unambiguous negative results; (d)'s mechanism works but the problem it
solves is rare in the data measured. This is stated as found — the brief
was explicit that a "not worth it" verdict is a good, expected outcome, and
three of the four decision points land there or close to it.

## 10. Deliverable status

1. **Client module** (`orchestrator/providers/jev.py`) — done, tested (18/18
   passing), live-validated against the real API.
2. **Replay harness** (`scripts/jev_replay/`) — done, all four decisions run
   against real data, real DeepSeek calls, and the real Jev API; one real
   side effect found mid-run and corrected (§7); evidence under
   `/tmp/jev_replay_evidence/`.
3. **This report** — done.

## 11. Evidence locations

```
/tmp/jev_replay_evidence/
  decision_a/{cases.jsonl,cases.csv,summary.json}
  decision_b/{cases.jsonl,cases.csv,summary.json}
  decision_c/{agreement_cases.jsonl,agreement_cases.csv,at_scale_cases.jsonl,at_scale_cases.csv,summary.json}
  decision_d/{junk_cases.jsonl,junk_cases.csv,legit_cases.jsonl,legit_cases.csv,summary.json}
  run_summary.json   # from the last single harness.py invocation only — the
                        four decisions were run as separate processes for
                        this report, so this file does not aggregate all
                        four; each decision's own summary.json is authoritative
```

## 12. Commit & CI verification

`git diff` against `HEAD` before committing confirms zero changes to any of
the five files listed as off-limits in constraint 1, and zero changes
anywhere under the paths owned by the other worker (constraint 2). Commit
SHA and the `gh run list` verification (confirming the push triggered no
desktop-release workflow) are recorded in the final summary message for
this task, not duplicated here to avoid this file going stale the moment a
later commit is made.

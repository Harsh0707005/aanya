# humanise — deterministic (+ optional, verified LLM) de-LLM post-processor

`orchestrator/humanise/` rewrites a block of outgoing text so it reads less like
default LLM output, **without changing what it says**. It is post-processing on
text only: it never touches `core.run()`'s reasoning or tool selection. Entry
points: the pure Python API, the `aanya-humanise` CLI, the registered `humanise`
tool (the full pass, only when the model calls it), and since 2026-11-22 the
**automatic cleanup pass** (`auto.py`, see the end of this file), a conservative
subset that runs on every reply and on prose sent through a tool.

Evidence citations below refer to the research dossier at
`~/Documents/Research/ai-detection-2026-10-19/ai-detection-dossier.md` (§ numbers).

## Honest framing — read this first

A deterministic pass **measurably reduces fingerprints but cannot guarantee any
detector scores the result human.** The dossier's own evidence says why:

- Detectors collapse under paraphrase: DIPPER took DetectGPT's TPR@1%FPR from
  **70.3% to 4.6%** (§6.1, §11 finding 8). That is the mechanism Stage 2 leans
  on — but it is a statement about detectors being fragile, not about any
  particular output being safe.
- No post-processor reliably beats a detector trained on the same distribution,
  and **Sadasivan et al. bound optimal detection** (§5.11.3, §11 finding 9) — the
  bound cuts both ways: it limits what detectors can do and what evasion can
  promise.
- The goal here is **measurable signal improvement with meaning preserved**, not
  undetectability. The metrics module reports what moved; nothing in this
  package claims a detector outcome.

Which rules the literature supports, and which it does not (§5.7.8 table):

| Fingerprint this pass targets | Evidence status | Rules |
|---|---|---|
| Interface artefacts (curly quotes, NBSP, zero-width, markdown residue) | **Strong** — "far more reliable" than style signals (§7.6) | typography |
| Excess vocabulary ("delves" 28×, "underscores" 13.8×, "showcasing" 10.7×) | **Strong, corpus-scale** (§5.7.2, Kobak *Science Advances* 2025) | lexicon (the measured words) |
| Repeated entity naming / parallel sentence openers | **Measured, qualitative** (§5.7.3, GLTR 2019) | openers |
| Structural convergence under RLHF (uniform shapes) | **Measured, small n** (§5.7.4, Cohen's d ≈ 1.01) | paragraphs, shapes |
| Sentence-length variance ("burstiness") | **Heuristic — no published TPR@FPR** (§5.7.1, §7.2) | sentences |
| Em-dash / semicolon density | **Folklore, signal now inverted** (§5.7.5); real as a style habit (§7.6) | punctuation (capped, not maximised) |
| Phrase lists ("tapestry", "testament", "realm") | **Folklore, unknown base rates, decaying** (§5.7.3) | lexicon (the observation-compiled tail) |
| Triadic lists, "Conclusion" restatement, generic transitions | **Plausible, untested** (§5.7.4, §5.7.5) | tricolon, boilerplate, transitions |

Where a rule is contested we took the well-evidenced side and kept the rest
conservative: triadic-list reduction defaults to re-punctuation only (the
third-item drop is off), punctuation reduction is capped rather than
maximised, and nothing here optimises for a detector score.

## Architecture: two stages, Stage 1 is the default

```
text ──► mask protected spans ──► Stage 1 (deterministic rules, by level) ──► restore
                                                   │
          AANYA_HUMANISE=deterministic+llm ?       ▼
                                      Stage 2: LLM rewrite (via the orchestrator's
                                      configured ModelProvider) ──► mechanical verify
                                                   │ pass            │ fail / error / timeout
                                                   ▼                 ▼
                                      Stage 1 polish ──► final    Stage 1 text (fallback, reason recorded)
```

- **Stage 1** is pure Python, stdlib only, no network, no model. It is the
  zero-cost, zero-risk floor and it is what runs by default.
- **Stage 2** is opt-in. It exists for what rules structurally cannot do:
  re-plan a paragraph, vary sentence architecture, reorder information, drop
  formulaic scaffolding. It goes through `orchestrator.config.load_provider()`
  — whatever `MODEL_PROVIDER` is set to — never a hardcoded vendor, model id or
  new SDK. It **fails open**: any exception, timeout, empty reply or
  verification miss returns the Stage-1 text with the reason recorded.
- After an **accepted** rewrite, Stage 1 runs once more as a polish, because a
  model will happily re-introduce the artefacts Stage 1 removed (observed live:
  DeepSeek put em-dashes back). Stage 1 is idempotent and invariant-preserving,
  so this is free.

### Stage selector and env flags

| Env var | Values | Default | Effect |
|---|---|---|---|
| `AANYA_HUMANISE` | `off` · `deterministic` · `deterministic+llm` (`llm`) | `deterministic` | `off` is a **proven identity** (byte-for-byte, no rule, no model). |
| `AANYA_HUMANISE_LLM` | `on`/`1` | off | Gate read by `llm.config_from_env()`; `process(stage="deterministic+llm")` forces it on. |
| `AANYA_HUMANISE_MODEL` | model id | provider default | Optional override passed to the configured provider's constructor. |
| `AANYA_HUMANISE_LLM_TIMEOUT` | seconds | 30 | Stage-2 call timeout; on expiry → Stage-1 text. |

The LLM call is never mandatory for the parser to work.

## Public API

```python
from orchestrator.humanise import humanise, analyse, process, RewriteResult, Metrics

humanise(text: str, level: str = "standard", seed: int = 0, markdown: bool = True) -> RewriteResult
analyse(text: str) -> Metrics
process(text, level="standard", seed=0, markdown=True, stage=None) -> RewriteResult   # stage from env when None
```

`RewriteResult`: `.text`, `.metrics_before`, `.metrics_after`, `.rule_counts`
(dict), `.changes` (ordered list of `{rule, offset, before, after, reason}`),
plus Stage-2 fields: `.stage`, `.deterministic_text`, `.llm_used`,
`.llm_fell_back`, `.llm_fallback_reason`, `.llm_latency_s`, `.llm_usage`,
`.llm_raw_text`, `.metrics_llm`.

`humanise` is **pure**: no globals, no clock, no locale, no env reads, no
filesystem beyond the bundled `rules.json`, no reliance on `hash()` (all seed
derivation is `hashlib`; every stochastic choice is a seeded `random.Random`
or a content hash). Same `(text, level, seed, markdown)` ⇒ byte-identical
output across runs, machines and `PYTHONHASHSEED` values (tested).

Keyword-only extras for tests/tuning: `enabled: set[str]` (restrict which rule
families may fire; `set()` ⇒ identity), `rules: dict` (swap the data file in
memory), `llm: LLMConfig`.

## Hard guarantees (each has a test in `orchestrator/tools/tests/test_humanise.py`)

1. **Meaning is inviolable.** Before any rule runs, `masking.mask()` replaces
   every protected span with an opaque placeholder and `restore()` puts the
   bytes back exactly: front-matter, fenced code, HTML tags/comments, table
   rows, inline code, markdown link destinations, URLs, emails, @handles,
   DOIs, arXiv ids, `[3]`-style and `(Smith 2020)`-style citations, Windows
   and POSIX paths, double-quoted material, ISO/slash/written dates, times,
   currency amounts, numbers with units/percent, version strings, bare
   numerals. Tests assert the **multiset of protected spans, all name-like
   capitalised tokens and all numerals** is unchanged at every level on every
   fixture, and that with all rules disabled `output == input` byte-for-byte.
2. **No fabrication.** Only restructuring, deletion of content-free rhetoric,
   and swaps declared in `rules.json`. A test proves every substituted word
   pair traces to a data-file entry and that no rule introduces a word that is
   not in the input or a declared replacement value.
3. **Deterministic.** See above.
4. **Conservative and stable.** `humanise(humanise(x)) == humanise(x)` at all
   three levels on every fixture — achieved structurally, not by hashing: every
   rule fires only on a pattern its own output no longer contains, caps are
   position-based or density-based fixed points, and the rule order is chosen
   so no later rule creates input for an earlier one.
5. **No behaviour change to ordinary replies.** Nothing imports this from the
   turn pipeline (`core.py` is grep-tested for it); existing registry/schema
   tests pass unchanged.

## Level vs stage (two independent axes)

These are **not** aliases. Mixing them up is the most common caller mistake.

| Axis | Values | Owns | Controlled by |
|---|---|---|---|
| **level** | `light` · `standard` · `heavy` | How aggressive Stage 1's deterministic rules are (which rule floors fire) | API/CLI/tool `level=` argument (default `standard`) |
| **stage** | `off` · `deterministic` · `deterministic+llm` | Whether Stage 1 / Stage 2 run at all | API/CLI/tool `stage=` argument, or `AANYA_HUMANISE` when omitted |

- `process()` / the CLI / the tool accept **both**. `humanise()` is Stage-1-only
  (plus an optional injected `llm=` config); it does not read the stage env flag.
- `stage="off"` is a proven identity: byte-for-byte input, no rule, no model —
  regardless of `level`.
- `stage="deterministic+llm"` still runs Stage 1 at the chosen `level`, then
  attempts Stage 2; Stage 2 failure falls back to the Stage-1 text.

## Levels

| Level | Adds |
|---|---|
| `light` | typography, lexicon (no structural edits) |
| `standard` | + transition thinning, dash/semicolon reduction, contractions, boilerplate removal, repeated-opener repair, long-paragraph splitting |
| `heavy` | + sentence split/join (variance injection), nominalisation→verb, tricolon reduction, equal-shaped-paragraph breaking |

Every rule has a **level floor** and a **cap** in `rules.json`. Caps are
expressed as densities per 1000 words the output must satisfy (so a second
pass finds nothing left to do) rather than raw "max applications", which would
not be a fixed point. Heavy therefore cannot shred a document: the caps are
small (e.g. ≤ 6 splits and ≤ 3 joins per 1000 words).

## Rules — what each does, its evidence, its guards, what it refuses

All data (lexicon, lists, templates, caps) is in `orchestrator/humanise/rules.json`;
edit it by hand to tune. Each rule family is one module under `orchestrator/humanise/rules/`.

### typography (`typography.py`) — floor: light — §7.6 interface artefacts
Curly quotes/apostrophes → straight; NBSP/thin/em/en/figure spaces → U+0020;
zero-width chars (U+200B/C/D, U+2060, U+FEFF) removed; a mid-line stray `##`
removed; one unpaired `**` removed. **Guards:** never inside a protected span
(the whole document is masked first, and a double-quoted span keeps its own
quote characters byte-identical). No cap: this is byte hygiene.

### lexicon (`lexicon.py`) — floor: light — §5.7.2 (measured) / §5.7.3 (folklore tail)
Exact, case-insensitive, word-boundary phrase swaps from `rules.json["lexicon"]`
(delve/delves/delved/delving into, showcase*, leverage-the/its/our…, utili[sz]e*,
robust, seamless(ly), tapestry/testament/realm/landscape phrases, pivotal,
intricate, underscores-the, crucial, paramount, plethora/myriad, in order to,
navigate the complexities of, embark on, harness the, bolster*, game-changer…).
**Guards:** inflected verb forms are listed explicitly so agreement is never
guessed; "leverage" only as a verb phrase (`leverage the/its/our…`), never the
financial noun; longest phrase wins; capitalisation shape preserved; values are
never keys (idempotent). **Refuses:** any swap not in the data file; all-caps
tokens; anything inside a placeholder.

### transitions (`transitions.py`) — floor: standard — §7.7 averageness; §5.7.5 (no detector validity)
Sentence-initial generic markers (moreover, furthermore, additionally, in
conclusion, it is important to note that, ultimately, overall, …) are deleted
and the next word capitalised; contrastive markers (that said, nevertheless,
on the other hand…) are swapped for their plain form (`still`, `but`) so the
contrast is kept. **Cap:** `keep_per_1000 = 2` — the first N marker-bearing
sentences keep theirs (position-based ⇒ fixed point); later ones are fully
drained, including stacked markers ("Moreover, it is important to note that…").
**Refuses:** markers not at sentence start; headings; raw blocks.

### punctuation (`punctuation.py`) — floor: standard — §7.6 style habit; §5.7.5 folklore ⇒ capped
An em/en/spaced dash or semicolon joining two **independent** clauses (left ≥3
words with its own clause, right starts with a subject-like token and ≥3 words)
becomes a full stop with the right clause capitalised; a dash before a
dependent phrase becomes a comma. **Cap:** leaves ≥ 1 dash and ≥ 1 semicolon per
1000 words (floor of one per document). **Refuses:** list-style semicolons,
hyphens inside words, anything adjacent to a placeholder, headings.

### contractions (`contractions.py`) — floor: standard — §7.6/§7.7 register marker
`it is→it's`, `does not→doesn't`, `cannot→can't`, … from the data map, prose
only. **Guards:** skipped in any paragraph showing a formal/legal signal
(`hereby`, `pursuant`, `shall`, `whereas`, …); below `heavy` the paragraph must
already contain a contraction (register check) before more are added.
**Refuses:** headings, lists, raw blocks.

### boilerplate (`boilerplate.py`) — floor: standard — §5.7.4 ("Conclusion" restatement: plausible, untested ⇒ content-free templates only)
Two safe operations. `strip_prefixes`: a formulaic opening **frame** that ends
at a clause boundary ("In today's fast-paced world, X") is removed and X kept
capitalised — a trailing real claim is **never** dropped, even one with no
number to protect it. `drop_sentences`: whole content-free sentences
(greetings, "I hope this helps", "the possibilities are endless", …) are
deleted only when a template matches the **entire** sentence, it carries no
protected placeholder, and no capitalised token past its first word — so
removing it provably loses nothing.

### openers (`openers.py`) — floor: standard — §5.7.3 GLTR parallelism / repeated entity naming
In a run of ≥2 consecutive sentences opening with the same determiner +
lowercase noun phrase + number-marking verb ("The system is… The system is…"),
later sentences get the matching pronoun (`It`/`They`, chosen by the verb).
**Refuses:** a capitalised (name-like) head — "Smith is… Smith is…" is left
alone; any case where the verb's number is not in the data lists. The
alternative "convert to a subordinate clause" was **not** implemented: it needs
a connective, which the no-fabrication rule forbids.

### paragraphs (`paragraphs.py`) — floor: standard — §5.7.4 paragraph symmetry (plausible, untested)
A prose paragraph with ≥6 sentences **and** ≥150 words is split at the sentence
boundary nearest its word midpoint. Structural fixed point (each half is below
the threshold).

### sentences (`sentences.py`) — floor: heavy — §7.2 within-document variance (weak isolated feature; directly controllable)
**Split** a sentence of ≥24 words at `, and` / `, but` / `, so` only when the
left side has a finite verb and the right side starts with a subject-like
token and has ≥4 words; the coordinator is dropped. The comma is **required**:
a bare "X and Y VERB" is phrase coordination with a shared verb ("a build
chain and a JS framework would've been overhead") and splitting it corrupts
meaning. **Join** two adjacent sentences each <10 words when the second starts
with a pronoun/determiner and the merged sentence is ≥10 words (so the result
is never itself a join candidate — fixed point). Which eligible pair joins is a
deterministic content hash (≈55%), so variance is injected deliberately rather
than every candidate firing. Caps: 6 splits, 3 joins per 1000 words.
**Deliberately refused:** relative-clause splitting ("X, which…"). Pronominalising
the antecedent cannot be done safely without parsing ("first, who are the
typical subjects" has no nominal antecedent) and getting it wrong rewrites
meaning. It was built, caught corrupting a real fixture, and removed.

### nominalisation (`nominalisation.py`) — floor: heavy — §7.5 syntactic complexity
Closed patterns only: "the implementation of"→"implementing", "conduct(ed/s/ing)
an analysis of"→"analyse(d/s/ing)", "is able to"→"can", … with explicit
inflections. Cap 4 per 1000 words.

### tricolon (`tricolon.py`) — floor: heavy — §5.7.4 (plausible, untested ⇒ meaning-identical move only)
A standalone three-item list of short items "X, Y(,) and Z" becomes "X and Y
and Z" (polysyndeton; identical meaning, broken parallelism). **Guards:** items
≤2 words; the match must not sit inside a longer list (a 4+ item series is
left alone — converting a 3-window inside it would both mangle the list and
re-fire next pass). The third-item **drop is OFF by default**
(`drop_restated_third: false`); when enabled it fires only if the third item is
a listed restatement of an earlier one. Cap: leaves ≥1.5 per 1000 words.

### shapes (`shapes.py`) — floor: heavy — §5.7.4 structural convergence; §7.2
When ≥3 prose paragraphs have a coefficient of variation of length < 0.12, the
longest is split at its midpoint. Fires at most once per document; a no-op once
the document is already varied.

### Rule order (why it matters)
typography → lexicon → nominalisation → transitions → boilerplate → punctuation
→ tricolon → contractions → sentences → openers → paragraphs → shapes. Each
later rule may consume what an earlier one produced, never the reverse:
transitions run before boilerplate (draining "In conclusion," exposes a
content-free closer), punctuation before tricolon (a dash→comma can create a
comma list), sentences before openers (opener runs are computed on the final
sentence structure). Every one of these was found by the idempotency test.

## Stage 2 verification — deterministic, not a second opinion

`verify.verify(stage1_text, llm_text)` compares:

1. **Protected spans** — exact multiset of masked spans (code, URLs, paths,
   numbers, dates, currency, quotes, citations, HTML). A dropped number, a
   changed URL, an altered quote, an extra mention of a figure — all fail.
2. **Names** — the *set* of name-like capitalised tokens, position-independent:
   a capitalised token whose lowercase form never appears as an ordinary word
   in either text (names never do; a word moved to a sentence start almost
   always does). Possessives folded. Sets, not multisets: fewer mentions (a
   pronoun) is fine; a dropped or invented name is not.
3. **Negations** — the count of `not / n't / no / never / none / without /
   cannot / …` must match, so polarity cannot be flipped silently.

Any failure ⇒ the Stage-1 text is used and the reason is recorded in
`llm_fallback_reason`; the model's raw output is kept in `llm_raw_text` for
audit. **Known limit, stated plainly:** a paraphrase that drops a claim
carrying no number, name or negation is not caught by these checks. That is
why Stage 1 — which cannot drop such a claim — is the default, and why Stage 2
stays opt-in.

## Metrics (`metrics.py`)

Computed over masked text so a number/URL counts as one token and is never
split. Sentence splitter handles abbreviations (always vs. only-before-a-number,
so "The cat sat." ends a sentence but "Sat. 5 Jan" does not), decimals (masked),
ellipses, and never splits inside a placeholder.

| Metric | What | Evidence note |
|---|---|---|
| sentence mean / stdev, burstiness (mean \|Δ\| of consecutive lengths), 5-word histogram | §7.2 | weak isolated feature; reported, not a detector |
| paragraph length CV | §5.7.4 | plausible, untested |
| AI-lexicon /1000 | §5.7.2 | measured (for the Kobak words) |
| generic transitions /1000 | §7.7 | heuristic |
| em-dash + semicolon /1000 | §7.6 / §5.7.5 | style habit / folklore |
| contractions /1000 | §7.6 | register |
| repeated sentence-opener rate | §5.7.3 | measured, qualitative |
| triadic lists /1000 | §5.7.4 | untested |
| TTR **and MTLD** | §7.3 | TTR is length-dependent; MTLD is the length-robust companion |

`report.py` renders a side-by-side table for raw / deterministic /
deterministic+llm, a per-rule count table, a unified diff, a change log with
reasons, LLM latency and token usage, and serialises everything to JSON.

## CLI and tool

```
aanya-humanise [FILE] [--level light|standard|heavy] [--stage off|deterministic|llm]
               [--seed N] [--no-markdown] [--report | --json]
```
Reads FILE or stdin; writes the text (or the report) to stdout.

Tool `humanise(text, level?, stage?, markdown?, report?)` — registered via
auto-discovery of `orchestrator/tools/humanise.py` (same path as every other
tool; nothing special is wired in `core.py`). Accepts:

| Arg | Required | Values / default |
|---|---|---|
| `text` | yes | non-empty string |
| `level` | no | `light` · `standard` (default) · `heavy` |
| `stage` | no | `off` · `deterministic` · `deterministic+llm` (omit → `AANYA_HUMANISE`) |
| `markdown` | no | bool, default true |
| `report` | no | bool, default false — append metrics/diff report after `---` |

Returns the rewritten text with a one-line `[humanise stage=… rules=…]` header
(or the report trailer when `report=true`). It is classified PLATFORM (a text
transform of the caller's own text) and is **not** referenced from the turn
pipeline.

### Fail-open contract (tool wrapper)

- **Invalid caller input** (empty / non-string `text`, unknown `level`) → a
  short `error: …` string. There is no text worth preserving.
- **Any internal failure** (rule crash, Stage-2 crash, report render crash) →
  the **original `text` byte-for-byte**, never raised to the orchestrator, with
  a header like `[humanise degraded=KeyError]` and **no alteration of the
  text itself**. The wrapper must never replace the caller's prose with
  `error: ExcType: …`.

Library Stage 2 already fails open to Stage-1 text on its own; the tool
wrapper's catch-all is the last line of defence so a bug in the wrapper or
report path cannot wipe the user's content.

## Fixtures and demo

`orchestrator/tools/tests/fixtures/humanise/`: `plain_prose`, `ai_flavoured`
(synthetic, ~130 words), `markdown_rich`, `numbers_citations`, `short_text`,
`every_rule`, and real aanya output pulled read-only from the local `exchanges`
table (`real_trading_levels`, `real_entity_research`, `real_static_site`) plus
a research-document passage (`real_research_passage`, dossier §7.7). A fourth
DB reply was pulled and discarded because it contained a private individual's
name. See `docs/humanise-demo.md` for the measured before/after run.


## Automatic cleanup pass and writing rules (added 2026-11-22)

Two layers act on everything aanya writes.

**1. Writing rules in the prompt** (`orchestrator/prompts/writing_style.md`,
appended to the stable system prompt; `AANYA_WRITING_STYLE=0` removes it). This
is where most of the effect comes from, because the strongest signals are
structural and no rule-based pass can fix them: keep to the facts given, exact
names and numbers, no stock vocabulary, no "not X but Y", no habitual triads,
uneven sentence and paragraph lengths, pronouns after first mention, no
formula openers or closers, no "Moreover/Furthermore", contractions, plain
keyboard punctuation, continuous prose in anything sent for the person, and
the person's own voice.

**2. The automatic pass** (`orchestrator/humanise/auto.py`,
`AANYA_HUMANISE_OUTPUT=all|replies|off`, default `all`). No model call, about
1-8 ms, fails open.

| Where | Hook | What is cleaned |
|---|---|---|
| Every final reply | `core._run_loop`, before the exchange is logged | the reply text |
| App calls that send or publish | `tools/registry._execute_routed`, after the confirmation gate | string arguments named body, text, message, content, html, caption, comment, description, note, reply, summary, bio; subject/title when they carry a dash or curly quote |
| `make_file` | same hook | `content`, for .md .txt .docx .pdf .rtf .doc only |

Rules used: typography, lexicon (minus words that are also technical terms:
robust, seamless, intricate, pivotal, paramount, crucial, myriad, bolster,
harness), punctuation, transitions, then a final sweep that removes every
remaining em/en dash (a short label gets a colon, a number range a hyphen, a
line end a comma). Not used: boilerplate (drops sentences), openers
(pronoun swaps), contractions (produced "Can we've a call" on a real email)
and all restructuring rules.

Never touched: code blocks, inline code, URLs, table rows, numbers, dates,
quoted material, names; text that appears in the run's own request (the
person's exact words); arguments of GitHub/GitLab/Bitbucket actions; data and
code files.

**Watermarks.** A statistical watermark lives in the model's word choices, so
neither layer affects it and nothing here tries to. As of 2026-11: OpenAI's
API watermark (textGrain) is opt-in and off by default, and aanya does not
opt in; Google documents SynthID text for the Gemini app, not the API. A
report that Claude API text is watermarked could not be confirmed.

Measured on DeepSeek, one email and one post (counts before -> after rules +
pass): em/en dashes 4 -> 0, curly quotes 5 -> 0, bullets 3 -> 0, bold lead-ins
1 -> 0, contrast constructions 1 -> 0. Two samples, so this shows direction
only. No detector was run.

Tests: `orchestrator/tests/test_humanise_auto.py`.

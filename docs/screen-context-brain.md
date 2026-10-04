# Screen context — brain side (stage 2)

Stage 1 (`docs/screen-context-card.md`) builds the card. This is the
contract stage 3 (voice wiring) needs: what to send, what comes back, and
what to do with each machine-readable signal. Implementation:
`orchestrator/screen_context.py`, wired into `orchestrator/server.py`'s
`/ask` and `/ask/stream`.

## Request

`POST /ask` / `POST /ask/stream` gained one optional field on the existing
JSON body:

```json
{
  "text": "what does this error say",
  "conversation_id": "...",
  "screen_context": { "v": 1, "kind": "screen_context", "...": "..." }
}
```

`screen_context` is the card exactly as produced by
`createScreenContextCollector().onUtteranceEnd()` / `.peek()` / `.release()`
(`desktop/lib/screen-context.js`) — no transformation needed. Sending
nothing, `null`, or omitting the field entirely is identical: the request is
processed exactly as it was before this feature existed (see "No-card
guarantee" below).

Any card whose `v` is not `1`, or whose `kind` is not `"screen_context"`, or
that isn't a JSON object at all, is **silently ignored** — treated as if no
card were sent. A card with `screen_related: false` (the frozen
`NO_SCREEN_DATA_CARD`) is also a no-op. None of these are errors; the
request never 400s because of a malformed or negative card.

## Response

`AskResponse` (both the plain `/ask` JSON body and the `/ask/stream`
`{"type":"answer",...}` SSE event) gained two fields, present **only** when
a positive card was actually processed:

```json
{
  "answer": "...",
  "screen_context_signal": "resolved",
  "screen_context_candidates": [ { "window_id": 341, "app": "Safari", "title": "Inbox" } ]
}
```

Both are omitted (not `null` — genuinely absent from the JSON, via
`response_model_exclude_none=True`) on every request that carried no
usable card. `screen_context_candidates` is only ever present alongside the
`ambiguous` or `need_frames` signals.

### Signals

| `screen_context_signal` | Meaning | What stage 3 should do |
|---|---|---|
| *(absent)* | No card was sent, or it was malformed/negative/empty. | Nothing — this is the plain transcript-only path. |
| `not_screen_related` | The device's gate fired (a deictic word, or pointer motion), but the brain's own arbitration is CONFIDENT the utterance isn't actually about the screen. | Call `discard()` on the collector. The `answer` was produced from the transcript alone — treat it exactly like a no-card turn. |
| `resolved` | The brain found what it needed (text, AX, and/or an already-attached image) and answered the actual question. | Nothing extra. If you want to keep the collector armed for a fast follow-up, that's a stage-3 policy choice; `discard()` is always safe. |
| `ambiguous` | Two or more windows are genuinely plausible referents and the utterance doesn't disambiguate. `answer` will typically already be a clarifying question (the model was told to ask when it matters). | Nothing extra is required. If you want to let the very next utterance answer the clarification without needing a fresh wake word, that's a stage-3 UX choice; `screen_context_candidates` names the options. |
| `need_frames` | A candidate window's OCR/AX text wasn't enough (the device itself decided this — `windows[].pixels_needed`) and no image bytes were attached to this request. `answer` is a best-effort text answer, possibly saying a closer look is needed. | **Do not recapture the screen.** The collector already holds the full-resolution buffer for that window in memory (it was captured once, for OCR, whether or not `pixels_needed` needed it). Call `release(windowIds)` for the candidate ids (base64 of what is already held) and resubmit the SAME utterance once, reusing the same voice-turn entry. `screen_context_candidates` names which `window_id`(s) are needed. |

**Design intent for the two-phase flow** (`need_frames` → `release()` →
resubmit): sending a card via `peek()` (metadata only, no bytes) first lets
most turns resolve on text alone with zero image upload/token cost. Only
when the brain actually asks for pixels does the device pay the
base64/upload cost — via `release()`, which is still just encoding buffers
it already captured, never a second `screencapture`. Sending a card via
`release()` up front (bytes already attached) also works — the brain uses
whatever's already there and only returns `need_frames` if a needed window's
bytes still aren't present (e.g. a new window became relevant that wasn't
part of the original `release()` call, which shouldn't normally happen
since `release()` encodes every held buffer).

## What the brain actually does (`orchestrator/screen_context.py`)

1. **Relevance arbitration** — skipped entirely when the card's `reason` is
   pure `pointer_motion` (physical cursor movement, trusted at face value).
   Run as one independent, tool-less LLM call (mirrors
   `turn_limit_inspector.py`'s shape) whenever `reason` contains `deictic`
   (the device's word list is deliberately over-inclusive — "this", "that",
   "here" fire on a lot of ordinary speech). **Asymmetric by construction**:
   any failure, timeout, or unparseable reply defaults to `related=True`
   (the opposite fail direction from `turn_limit_inspector`, which defaults
   to stopping — here the safe default is to keep processing the screen
   context). The prior turn (fetched via the conversation store, or the
   most recent exchange if there's no `conversation_id`) is always included
   in the prompt so a bare follow-up ("continue", "try again", "is it
   stuck") is judged in context instead of being marked unrelated for
   having no deictic word of its own.

2. **Referent resolution** (`resolve_referent`, pure/deterministic), in
   order — the first one that produces a target wins:
   a. **Named window** — the transcript shares a real token with a window's
      app/title (e.g. "was that in Slack or Safari" names both; both are
      used — that's a legitimate multi-window comparison, not ambiguity).
   b. **Locator phrase** — a directional phrase ("top left", "bottom
      right", "top", "left", …) maps to a fractional region of the
      *top-ranked* window and re-ranks that window's OCR boxes/AX nodes so
      the ones inside that region come first. **A locator always outranks
      pointer position** — this is what makes "cursor parked top-right, but
      the question is about the bottom-left" resolve correctly instead of
      being pulled toward wherever the mouse happened to be.
   c. **Enclosure** — when `pointer.enclosure` is present, the closed
      polygon is the region the user means (stronger than a plain trail,
      weaker than a locator or a named window). OCR boxes and AX nodes
      whose centre lies inside it are the only evidence shown for that
      window, under an explicit `the user circled this region:` line.
      A page summary outside the polygon is not presented as the target.
   d. **Pointer proximity** — with no naming, no locator, and no
      enclosure, the AX node/OCR box nearest the last pointer dwell (or
      last click, or the cursor). When the pointer swept more than one
      item, the evidence still names that single rest as
      `at the pointer: "..."` and keeps the sweep line as the trail of
      what else was passed over. Pointed text is labelled
      `text (pointed at)` and the rest of the page
      `text (page, not pointed at)`. `pointer.trail_bbox` is the crop
      hint the vision note uses when a crop was attached.
   e. **Top-ranked window's own text** — the fallback. If the top two
      windows are within `_CLOSE_SCORE_MARGIN` of each other and nothing
      above disambiguated them, the result is `ambiguous` instead of a
      guess.
   Every window on the card is a candidate; resolution never truncates the
   list (see the "no window cap" evidence below).

3. **Text before pixels** — a window only needs pixels when the device
   already flagged it `pixels_needed` (its own OCR/AX-coverage heuristic).
   If frames are already attached for that window, a vision call
   (`vision.analyze_multi`, the same model-agnostic `ModelProvider` path
   every other vision use in this project goes through) describes it and
   the description is folded into the evidence text — never handed to
   `core.run` as raw image bytes; `core.run`'s own message construction is
   untouched. If frames are NOT attached, the signal is `need_frames`
   instead of guessing.

4. The final evidence (ranked OCR/AX text, plus a vision description when
   used) is prepended to the original transcript as a bracketed
   `[Screen context: ...]` block — the same additive-text pattern
   `attachments.augment_query()` already uses for uploaded files — and the
   **normal agent loop** (`core.run`, with all its tools/memory/etc.)
   answers from that augmented text. This module never bypasses `core.run`
   or answers on its own; it only decides what `core.run` gets to see.

## No-card guarantee

Verified in `orchestrator/tests/test_screen_context.py`
(`test_ask_without_screen_context_is_byte_identical`): a request with no
`screen_context` field never imports `orchestrator.screen_context` at all
(`server._augmented_query_and_screen_outcome` short-circuits on
`payload.screen_context is None`), so there is zero added latency and the
response body is exactly `{"answer": ..., "attachments": [...]}` — no
`screen_context_signal`/`screen_context_candidates` keys present.

## Locator grammar

Directional phrase → fractional region of the target window, `(x0, y0, x1,
y1)` as fractions of that window's own bounds (not the whole screen):

| Phrase | Region |
|---|---|
| "top left" / "upper left" | (0, 0, 0.5, 0.5) |
| "top right" / "upper right" | (0.5, 0, 1, 0.5) |
| "bottom left" / "lower left" | (0, 0.5, 0.5, 1) |
| "bottom right" / "lower right" | (0.5, 0.5, 1, 1) |
| "center" / "centre" / "middle" | (0.25, 0.25, 0.75, 0.75) |
| "top" / "upper" | (0, 0, 1, 0.34) |
| "bottom" / "lower" | (0, 0.66, 1, 1) |
| "left" | (0, 0, 0.34, 1) |
| "right" | (0.66, 0, 1, 1) |

Compound (two-word) directions are matched before the single-word patterns,
so "top left" is never swallowed by the bare "top" pattern. This is a
**ranking filter**, not a crop: it reorders which OCR boxes/AX nodes are
considered first, and is never turned into a capture rectangle by this
module. If stage 3 (or a future stage) ever wants an actual pixel crop for
a tighter look, `locator_rect_for_window()` already returns the rect in
global screen points — the same coordinate space `docs/screen-context-card.md`
uses everywhere else — so a crop request can reuse it directly instead of
inventing a second rectangle convention.

## Ambiguity output

```json
{
  "screen_context_signal": "ambiguous",
  "screen_context_candidates": [
    {"window_id": 341, "app": "Slack", "title": "General"},
    {"window_id": 9674, "app": "Notes", "title": "Scratch"}
  ]
}
```

The augmented text handed to `core.run` includes the same candidate list and
an instruction to ask the user which one only if the answer genuinely
depends on it — so the actual clarifying question (if any) comes back as
ordinary natural language in `answer`, produced by the normal agent loop,
not synthesized by this module.

## Snip mode (voice fast path)

For "aanya, what is this / what does this mean / read this / translate this"
the desktop sends ONE annotated screenshot instead of a card, and the brain
answers with a single tool-less vision call. No OCR, no accessibility text,
no window enumeration, no agent loop, no memory retrieval, no `need_frames`
second pass.

### Request: `screen_snip` on `/ask` and `/ask/stream`

Sent INSTEAD of `screen_context`, never both. Invalid snips are ignored
exactly like an invalid card.

| field | meaning |
|---|---|
| `v` | `1` |
| `kind` | `"screen_snip"` |
| `mime` | `image/jpeg` or `image/png`, matching the bytes (magic-checked) |
| `image_b64` | the image, at most 4 MB decoded |
| `crop_b64` | `full+crop` only: the close-up, second image |
| `mode` | `crop`, `full`, or `full+crop`. The mode that actually happened: a crop that fell back is reported as `full` |
| `annotation` | `trail` (pen stroke of the cursor path), `box` (translucent highlight), `trail+box`, or `none` |
| `display`, `pointer`, `app`, `window_title` | optional context; `app` and `window_title` are shown to the model |
| `ms` | desktop-side build timings |

### Response

Normal `answer` shape plus `screen_context_signal`:

- `snip_answered`: the vision call answered. The agent did not run. The
  exchange is logged (question and answer text only, never pixels), quota is
  charged in production, and the voice `spoken` pass still runs.
- `snip_escalated`: the user asked to DO something (or the model replied
  `ESCALATE: <description>`). The normal agent ran with the description of
  what is pointed at appended to the question.
- absent: the snip was ignored or failed (no vision provider, error, timeout,
  invalid); the request ran as a plain ask.

`screen_snip_ms` (`{"model": ms, "total": ms}`) rides on the answer for the
snip-answered and escalated cases.

### Brain settings

| env | default |
|---|---|
| `AANYA_SCREEN_MODE` | `snip` (`card` restores the old path) |
| `AANYA_SNIP_PROVIDER` / `AANYA_SNIP_MODEL` | unset: `gpt-4.1-mini` if `OPENAI_API_KEY` is set, else `grok-4.20-0309-non-reasoning` if `GROK_API_KEY` is set, else `VISION_PROVIDER` / `VISION_MODEL`. A failed call retries once on the other default. Setting either variable pins one provider with no retry. |
| `AANYA_SNIP_TIMEOUT_S` | `8` |

The image is held in memory, sent only to the configured vision provider, and
never persisted or logged.

### Desktop settings (`desktop/lib/screen-snip.js`, `SNIP_DEFAULTS`)

`AANYA_SNIP_MODE` (`crop`), `AANYA_SNIP_ANNOTATION` (`trail`),
`AANYA_SNIP_LONG_EDGE` (`1568`), `AANYA_SNIP_FORMAT` (`jpeg`),
`AANYA_SNIP_QUALITY` (`85`), `AANYA_SNIP_CROP_PAD_PT` (`120`). The crop is
never smaller than about 700x450 pt (centred on the marked spot, kept inside
the display) so the question can be read against its surroundings. These
defaults come from a benchmark of 12 realistic screens x 8 formats x 9 models
(crop plus the cursor trail scored 1.92/2 and found the target 12/12 with fewer
image tokens than the full screen; unannotated snips and two-image sends were
worse or costlier; reasoning models took 3-19 s, `gpt-4.1-mini` a median 1.2 s at
about $0.0009 per call). Any snip failure silently falls back to the card path, then to no screen.

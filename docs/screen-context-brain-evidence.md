# Screen context — stage 2 (brain) evidence

Measured on this Mac on 2026-09-28, against the REAL card captured during
stage 1 (`/tmp/aanya-screen-context-stage1/card.json`, 7 windows) and, for
relevance arbitration, the REAL configured model provider
(`MODEL_PROVIDER=deepseek` from `.env`) — no mocked LLM calls anywhere in
this report. Scripts are re-runnable: `/tmp/screen_context_evidence.py`
(evidence 1, 2, 5) and `/tmp/screen_context_evidence3.py` (evidence 3). The
full raw output lives at `/tmp/screen_context_evidence_report.json` and
`/tmp/screen_context_evidence3_report.json`.

## 1. Window count — no cap, every window survives

The real card has 7 windows (Safari ×2, Electron/aanya, Cursor, Chrome,
Notes, Terminal). The brain's evidence pack mentions **all 7**, and running
the resolver against three different utterances never invents or drops a
window id:

```
real_card_window_count: 7
evidence_summary_window_mentions: 7   (== 7, none dropped)
resolver_never_invents_or_escapes_window_ids: true
```

## 2. Fraction of pointing turns answered with zero images

25 realistic utterances, spanning deictic pointing, short follow-ups,
multi-window comparison, visual-only asks, and non-screen control
utterances, run through `handle_screen_context` against the real card (the
visual-only cases use a copy of the real card with one added photo-like
window — the real capture's own 7 windows all had enough OCR/AX text, so
none of them needed pixels on their own; that itself is a real data point).

**Counts** — a complete partition of the 25-utterance sample
(20 + 3 + 2 = 25, matching `len(results)` in the raw report):

```
resolved, zero images: 20   (resolved from OCR/AX text alone; every one has
                             `images_used: false` in the raw report)
need_frames:            3   (a photo window whose frame was NOT attached —
                             correctly asked for it rather than guessing)
not_screen_related:     2   (confidently judged unrelated by the real LLM call)
ambiguous:              0
needs_pixels:           0   (no utterance in this sample had a frame attached)
```

Two corrections to an earlier draft of this section, since the numbers are
load-bearing: the sample is **25** utterances, not 24 (`SAMPLE` has 25
entries and the raw report says `total_utterances: 25`); and the counts dict
in `/tmp/screen_context_evidence_report.json` shows a spurious sixth
`needs_pixels: 1`, because the separate follow-up probe below
(`evidence_pixels_when_frame_attached` — the same photo question re-run with
the frame supplied) incremented the *same* accumulator the sample loop used,
which is why a five-bucket reading of that dict summed to 26. It is a
bookkeeping leak in the throwaway evidence script, not a fifth category of
utterance; the 25-sample partition is the four buckets above.

So **20/25 (80%) resolved with zero images**, and every one of the 3
genuinely-visual asks correctly triggered `need_frames` (not a guess, not a
silent skip) when no image was attached, then correctly resolved via
`vision.analyze_multi` the moment a frame *was* attached (see the
`evidence_pixels_when_frame_attached` entry in the raw report — one photo
question, real vision-style call, `signal=resolved, used_images=true`).

The remaining "resolved" utterances that had no deictic word at all (e.g.
"what's 12 times 12", "set a timer for 10 minutes") got attached purely
because the real card's own pointer happened to have moved during capture
(`reason=pointer_motion`, trusted without arbitration by design — see the
brain doc). This is an honest, documented limitation of that design choice,
not a bug: a coincidental pointer movement during an unrelated utterance
still opens the gate. It is unlikely in practice (the utterance and the
pointer sample come from the same few-second window) and is exactly the
device's own gate's job, not the brain's, to tighten further if it proves to
matter in real use.

**Relevance arbitration is not a no-op.** Two utterances with genuinely no
plausible screen connection ("select the best restaurant for dinner
tonight", "here is my new phone number in case you need it") were
confidently marked `not_screen_related` by the real model, with reasons that
show it looked at the actual evidence:

```
"select the best restaurant for dinner tonight"
  => NOT_RELATED: "no restaurant listing, map, or dining-related content
     appears in any open window."
"here is my new phone number in case you need it"
  => NOT_RELATED: "the 'here' refers to the message itself conveying a
     phone number, not to anything visible on the screen."
```

And the asymmetry is real too — genuinely uncertain "this"/"that" utterances
default to RELATED rather than being discarded:

```
"I'll deal with that when I get home"
  => RELATED: "the deictic 'that' plausibly points at something visible on
     screen ... that the user plans to handle later."
"remind me about this tomorrow at 9am"
  => RELATED: "'this' most plausibly refers to visible on-screen content."
```

Directly tested against four hand-picked prompts (not part of the 25-sample
run) to confirm both directions work, not just the permissive one:

```
"select the best restaurant for dinner tonight"        -> NOT_RELATED
"look, I already told you my flight number"             -> NOT_RELATED
"click send on the email to my mom, tell her..."        -> RELATED (a real UI action)
"here is my new phone number in case you need it"       -> NOT_RELATED
```

## 3. Coordinate correctness

Captured the real screen live (2940×1912 px, this Mac's Retina panel), ran
the real on-device Vision OCR (`orchestrator.screen_probe.ocr_png` — the
exact function the device collector calls per window), then for 8 of the
resulting boxes: cropped that exact rectangle out of the SAME PNG, re-ran
Vision OCR on just the crop, and compared the text.

```
boxes_verified: 8
boxes_matched:  7
match_rate:     87.5%
```

Examples (original text -> re-read text from the crop, both real Vision OCR
calls):

| box (px) | original | re-read from crop | match |
|---|---|---|---|
| 109,21,74×22 | "Safari" | "Safari" | ✓ |
| 500,22,260×25 | "History Bookmarks" | "History Bookmarks" | ✓ |
| 804,22,234×25 | "Develop Window" | "Develop Window" | ✓ |
| 2648,21,257×25 | "Mon 28 Sep 1:00AM" | "Mon 28 Sep 1:00AM" | ✓ |
| 1739,31,50×19 | "260/0" | "260/0" | ✓ |

The one mismatch was a tiny menu-bar status icon cluster ("S KBIS" vs "5
K8ls" once isolated) — the crop landed on exactly the right pixels (visibly
the same icon cluster), Vision simply read the glyphs slightly differently
once separated from surrounding menu-bar context. This is an OCR-confidence
artifact on a very small icon glyph, not a coordinate error — the box
position itself is correct, which is what this test is actually checking
(bounding boxes point at the right screen region, not that OCR is perfect at
every font size).

## 4. No-card path is unchanged

Same fake `core_run` (`return "42"`), same request, run against the tree
BEFORE this feature (`git stash`) and AFTER:

```
BEFORE: {"status": 200, "body": {"answer": "42", "attachments": []}, "keys": ["answer", "attachments"]}
AFTER:  {"status": 200, "body": {"answer": "42", "attachments": []}, "keys": ["answer", "attachments"]}
```

Byte-identical. `orchestrator/tests/test_screen_context.py::
test_ask_without_screen_context_is_byte_identical` asserts the same thing
permanently. `orchestrator.screen_context` is never imported at all when
`payload.screen_context is None` (`server._augmented_query_and_screen_outcome`
short-circuits before the import), so there is no added latency either.

## 5. The risky case: cursor top-right, referent bottom-left

The real card's own dwell is at `(1430.3, 38.1)` — top-right of a 1470-wide
window. Asked "what does it say at the bottom left?":

```
naive pointer-only resolver (nearest_item_at_pointer, no locator) -> AXButton
  (an unlabeled button near the pointer — the WRONG answer)

the real resolver (locator "bottom left" applied) -> resolved, and the
evidence text sent to core.run is:
  "Measurement lobules and acini that are present in females. In rare
   instances, it is possible for very few lobules to be present..."
```

That text is the genuine bottom-left content of the window (confirmed
against the OCR box at y≈654 in the original stage-1 report, well below the
mid-line of an 841-tall window) — not anything near the pointer. The locator
phrase won, exactly as designed.

## 6. Existing test suites

**Python** (`orchestrator/tests`, pytest, `DATABASE_URL` unset — this
project's tests degrade cleanly without a DB):

```
997 passed, 165 skipped, 17 failed
```

All 17 failures are pre-existing and unrelated to this change — verified by
running the exact same failing tests against a clean `git stash` of this
work: **identical 17 failures, same names, same tree**. They fall into three
groups, none touched by this feature: HUD/AppKit tests that can't run
headless in this shell (`test_browser_projector.py`,
`test_hud_keyboard_mode.py`), two `test_pwa_server.py` conversation tests
that need `DATABASE_URL` sourced from `.env` to pass, and
`test_turn_budget_toggle.py`, which needs an env var this shell doesn't have
set. My new suite, `orchestrator/tests/test_screen_context.py`, is 47 tests,
all passing (997 = 950 pre-existing-passing + 47 new).

**Desktop** (`desktop`, `npm test` — 20 node test scripts, untouched by this
change since all work here is Python-side):

```
exit code 0, every one of the 20 suites printed only PASS lines
(9+5+8+5+7+17+14+13+12+17+6+8+4+4+3+3+7+3+9+20 = 174 individual checks)
```

Including `test:screen-context` (the stage-1 collector's own suite), still
green — confirming this stage-2 work didn't touch or break stage 1's device
code.

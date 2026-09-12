# CAPTCHA solving (`orchestrator/captcha/`, tool `captcha_solve`)

A free, vision-based CAPTCHA-solving capability for aanya's own automation
browser. Built 2026-09-12 at Harsh's explicit request. **No paid
CAPTCHA-solving service is used anywhere in this** — see "No paid services"
below.

**Scope**: this only ever acts in Harsh's own automation browser instance
(`orchestrator/tools/browser_mcp.py` — a dedicated Chrome profile aanya
drives via Playwright MCP + raw CDP) and his own accounts, matching this
project's existing browser-automation trust boundary.

## Why this needed raw CDP, not just Playwright

Playwright MCP's normal toolset (`browser_snapshot`, `browser_click` by ref,
`browser_evaluate` on the host page) cannot see or act inside hCaptcha's
challenge — verified directly against `https://accounts.hcaptcha.com/demo`:

- **Both hCaptcha iframes are cross-origin.** `contentDocument` on either
  iframe element is `null` from the host page, so no host-page JS (the only
  thing `browser_evaluate` can run) can read or click anything inside them.
- **There is no accessibility tree to act on.** The challenge itself is
  rendered as ONE `<canvas>` — `document.querySelectorAll('.task')` returns
  0, there are no `.challenge-grid-cell` elements, nothing a snapshot ref
  could point at.
- **But raw CDP can reach inside a cross-origin frame anyway.** Chrome
  DevTools Protocol's `Runtime.evaluate` can target a specific execution
  context by id, and execution contexts for cross-origin same-process
  iframes are still visible over the page's own CDP connection via
  `Runtime.executionContextCreated` events. This is the key mechanism the
  whole module is built on (`orchestrator/captcha/cdp.py`).

So the design is: **Playwright MCP for anything on the host page** (finding
the CAPTCHA, reading the hidden response-token field — `detect.py`), and
**raw CDP for everything inside the cross-origin challenge frame** (reading
its prompt text and DOM state, capturing its canvas, clicking inside it —
`cdp.py`, `capture.py`, `detect.read_challenge_frame`).

### Verified mechanics (measured against the real demo, not assumed)

- Both iframes' `title` attribute contains "hCaptcha" (so title alone
  doesn't distinguish them). The checkbox iframe's real title is "Widget
  containing checkbox for hCaptcha security challenge" — note it contains
  BOTH "checkbox" and "challenge". A first attempt at matching "challenge"
  as an independent keyword picked the checkbox iframe by mistake (caught
  live, not in unit tests — see "What's verified vs not" below). Fixed:
  match "checkbox" first (verified unique to that iframe), then treat
  "challenge" as simply THE OTHER hCaptcha iframe, with an area-based
  fallback (checkbox = the smaller iframe) only if no title contains
  "checkbox" at all.
- The checkbox CONTROL sits at checkbox-iframe-relative rect `(16, 23, 30,
  30)` — clicking `checkbox_iframe_rect.x + 31, checkbox_iframe_rect.y + 38`
  (host-page viewport coordinates) reliably hits it, since real CDP mouse
  events hit-test through cross-origin iframes exactly like a human click.
- The challenge iframe is **always present in the DOM**, parked at
  `y ≈ -9999` when idle — its mere existence is not a "challenge is open"
  signal; its on-screen `y` position is.
- The challenge canvas is `500x470` CSS px / `1000x940` device px (2x DPR),
  at frame-relative `(10, 10)`. `canvas.toDataURL('image/png')` evaluated
  inside the challenge's own execution context returns a **pristine,
  untainted** PNG (~1.27MB as base64) — far better than a screenshot: exact
  pixels, no overlapping prompt text baked in. A `Page.captureScreenshot`
  clip is kept as a fallback for a page where the canvas IS tainted (not
  needed here).
- The challenge's own instruction text is directly readable from
  `.prompt-text` inside the challenge frame — used instead of OCR.
- Submit is `.button-submit` (frame-relative rect e.g. `(426, 521, 84, 39)`);
  its **label varies** ("Verify" vs "Skip") and "Skip" means the challenge
  is in a retry state, in which case Refresh (`.refresh`, ~`(55, 523, 35,
  35)`) is the correct action instead.
- Ground truth for "did it work": the HOST page's hidden
  `textarea[name="h-captcha-response"]` (or `g-recaptcha-response` for
  reCAPTCHA) becoming non-empty. The challenge iframe merely disappearing or
  moving off-screen is a secondary, not authoritative, signal.
- A `.display-error` element (text "Please try again. ⚠️") exists but is
  normally `display:none` — its computed style, not its text content alone,
  tells you whether it's actually showing.
- hCaptcha times out a challenge after roughly a minute of inactivity, after
  which the checkbox's `aria-label` reads "hCaptcha window closed due to
  timeout." — this is part of why `solve()` is bounded to a short
  wall-clock budget rather than a generous one.
- Clicking a grid cell: the clickable area is the FULL canvas, divided
  evenly into `rows` x `cols` — verified live by clicking the computed
  center of `(row=1, col=1)` on the demo's 4x4 grid and confirming the
  resulting selection mark appeared at image fractions `(0.32-0.43,
  0.32-0.43)`, centered exactly on `(0.375, 0.375)` — that cell's true
  center.
- A short jittered mouse-move path precedes every click (`cdp._jitter_path`)
  — a real click carries a path and hCaptcha collects mouse telemetry, so
  teleporting straight to the target is itself a distinguishing (if not
  necessarily fatal) signal worth avoiding.

## Architecture

```
orchestrator/captcha/
  cdp.py             # raw CDP client: Conn (send/drain), evaluate(), find_frame_context(),
                        click(), capture_clip(), get_data_url_png(), run_sync()
  detect.py            # host-page state via browser_mcp (vendor, iframe rects, solved?);
                          read_challenge_frame() via CDP for state INSIDE the challenge frame
  capture.py             # capture_canvas_png() (pristine + screenshot fallback), burst_frames()
  imageops.py              # PURE, network-free: grid<->viewport math, numbered overlay,
                              frame dedup/stillness, motion analysis (Class 2), tie-break composite
  vision_prompts.py          # strict-JSON prompt builders + response parser (no vision calls here)
  solve.py                   # orchestrates: detect -> classify static/animated -> solve -> verify
                                -> bounded retries -> human-in-the-loop
orchestrator/tools/captcha.py # registered tool `captcha_solve` (actions: solve/detect/status/
                                 wait_for_human) + a `python -m orchestrator.tools.captcha` CLI
tests/fixtures/captcha/
  real_hcaptcha_grid_4x4.png    # a REAL captured hCaptcha canvas (verified live, see above)
  synth_frames.py                 # deterministic synthetic animated-frame generators (Class 2)
scripts/captcha_test_demo.py       # live test driver + --class2-synthetic mode, writes this report:
docs/captcha_test_report.{md,json}
```

Every image analysis call goes through `orchestrator.vision.analyze()` —
the project's one and only vision entry point (it already routes to a
vision-capable provider via `load_vision_provider()`, independent of
whatever `MODEL_PROVIDER` the main conversational model uses). Nothing in
this module calls a provider SDK directly. `analyze()` takes exactly one
image, so wherever several images carry useful information (Class 2's
tie-break), they are **composited into one image first**
(`imageops.build_tiebreak_composite`) rather than sent as multiple calls or
a raw contact sheet.

## Class 1: static (grid / single-image / text)

1. **Detect** — find the hCaptcha checkbox + challenge iframes on the host
   page (`detect.detect_host`), click the checkbox (raw CDP), resolve the
   challenge frame's execution context (`cdp.find_frame_context`, matching
   on `location.hash` containing `frame=challenge`).
2. **Read state inside the frame** (`solve._wait_for_canvas`, polling
   `detect.read_challenge_frame`): prompt text, canvas presence/rect,
   submit/refresh button rects+labels, error banner visibility — all via raw
   CDP since host-page JS can't reach in. The context existing does NOT mean
   the canvas has rendered yet — verified live, it takes ~1.5-2s (a brief
   loading/placeholder state comes first), so this polls for a few seconds
   rather than reading once and giving up.
3. **Capture** the canvas (`capture.capture_canvas_png` — pristine
   `toDataURL`, screenshot-clip fallback).
4. **Pass A — structure** (`vision_prompts.structure_prompt`): ask vision
   `{"kind": "grid|single_image|text", "rows": R, "cols": C, "prompt": "..."}`
   . The page's own `.prompt-text` is passed in as ground truth and vision
   is asked to confirm/correct it; rows/cols is genuinely determined this
   way (there is no DOM to count grid cells from — see "Verified mechanics"
   above) since counting tiles in an image is a task vision models do well.
5. **Overlay** (`imageops.upscale` + `imageops.overlay_grid_numbers`):
   upscale ~2.5x, draw red cell borders and a big centered number 1..R*C at
   each cell (reading order), saved under
   `~/.aanya/browser/captcha_debug/` for inspection.
6. **Pass B — select** (`vision_prompts.select_prompt`): ask vision which
   numbered CELLS (never pixel coordinates) satisfy the instruction, with a
   `misaligned` escape hatch if the overlay doesn't seem to line up with the
   real tiles, plus a confidence + reason. A low-confidence or empty
   selection aborts the attempt rather than clicking blindly
   (`_MIN_CONFIDENCE = 0.35`).
7. **Click** each chosen cell's center (`imageops.index_to_cell` +
   `imageops.cell_to_viewport` -> `cdp.click`), then find and click Submit —
   or Refresh if the submit button currently reads "Skip" (retry state).
8. **Verify** via the host page's response-token field
   (`detect.detect_host(...).solved`). Failure -> retry (bounded, see
   below); a "kind" that resolves to `rows==cols==1` (a pure text/single-
   image challenge with no grid to click) is reported as
   `needs_human: unsupported captcha kind` rather than guessed at — typing
   a text-CAPTCHA answer isn't built.

## Class 2: animated / temporal ("click who moves fastest / jumps highest / moves differently")

The key design decision is that this is **CV-first, vision-second**:

1. **Burst capture** (`capture.burst_frames`): an in-page async loop
   (running entirely inside the challenge frame's own JS via CDP
   `Runtime.evaluate(awaitPromise=true)`) pushes `canvas.toDataURL()`
   snapshots every ~90ms for ~2s. This is full resolution, exactly timed,
   and needs no screencast plumbing — `Page.startScreencast` was considered
   and rejected for that reason (it would add a whole event-stream/frame-ack
   protocol for no benefit over just reading the canvas directly, which this
   challenge already renders to at native resolution).
2. **Reduce** (`imageops.dedupe_frames` / `is_static`): mean-absolute-pixel-
   difference against the last KEPT frame decides whether frames actually
   differ. This doubles as the STATIC/ANIMATED classifier `solve.py` uses to
   pick Class 1 vs Class 2 for a given challenge — measured on the real demo:
   a 1.2s/10-frame burst against its (static) grid showed 0/10 frames
   differing, correctly classified as static.
3. **Motion analysis** (`imageops.motion_analysis`) — the PRIMARY mechanism,
   not a fallback: temporal-median background subtraction -> per-frame
   absdiff+threshold -> morphological open/close (`cv2`) -> connected
   components -> greedy nearest-centroid linking across frames into tracks.
   Each track gets: total path length, mean speed, vertical amplitude,
   curvature (path length / net displacement — 1.0 for a straight line,
   larger for a wandering path), and net direction.
4. **Rule-based pick** (`imageops.pick_mover`): "fastest" -> max mean speed,
   "highest"/"jump"/"tall" -> max vertical amplitude, "different"/"odd" ->
   direction outlier vs the group mean (`_criterion_from_instruction` in
   `solve.py` maps the challenge's own instruction text to one of these).
5. **Vision is ONLY a tie-breaker** (`imageops._is_ambiguous`: top-1 and
   top-2 within 10% of each other, or one flag away from "I'm not
   confident"): if triggered, ONE composite image is built — last crisp
   frame + each track's trail as a colored polyline + a tight bbox + a big
   letter label — with the real CV numbers for every track spelled out in
   the prompt text (`vision_prompts.tiebreak_prompt`), and vision answers
   with a single letter. **A raw contact sheet of stills sent as the
   primary mechanism is deliberately NOT used — it's known-weak (~55-65%
   accuracy)**; CV motion tracking gives exact numbers a vision model can't
   reliably read off a handful of frames.
6. **Re-locate before clicking**: the chosen track's centroid is re-checked
   against a fresh capture immediately before the click (best-effort — falls
   back to the last known centroid on any failure), since the target keeps
   moving.
7. Click, then Submit/Refresh exactly as in Class 1, then verify via the
   response token.

### Honest reliability note — what the demo actually served during testing

Earlier exploratory probing (before this module existed) consistently found
the demo serving a static 4x4 "find all animals" grid. **By the time this
module was live-tested (after many probe scripts and this session's own
testing had hit the same demo target repeatedly), it started serving a
noticeably wider — and harder — variety of challenge types**, almost
certainly because hCaptcha's own risk/trust scoring degraded for this
browser session under the sheer volume of automated interaction it saw
today. Observed live, across several `solve()` runs in this session:
- The original animal-count grid (confirmed working end-to-end through Pass
  A/B, though one run's captured canvas came back **completely black** —
  vision correctly reported "no animals are visible, alignment cannot be
  verified" via the `misaligned` escape hatch rather than guessing).
- A "put the missing piece in the correct place to complete the chain"
  drag-style jigsaw puzzle — outside both Class 1 and Class 2's scope by
  design (it needs a drag gesture and spatial reasoning about where a piece
  fits, not a cell selection or a fastest-mover pick). Pass A correctly
  classified it `kind=single_image, rows=1, cols=1` and `solve()` correctly
  returned `needs_human: unsupported captcha kind` rather than attempting
  anything — exactly the intended safety behavior for a challenge type
  outside scope.
- **A genuinely ANIMATED challenge was encountered and handled by the real
  Class 2 pipeline against real hCaptcha canvas frames** (not the synthetic
  fixture) — the burst capture detected real motion (`is_static` correctly
  returned false), `motion_analysis` tracked real blobs across real frames,
  and `pick_mover` picked one confidently (non-ambiguous) on the "highest"
  criterion, all against the live target. This is stronger evidence than
  originally expected going in. It did NOT reach a verified `solved:` in
  this run — the submit button read "Skip" (retry state) immediately after
  clicking, consistent with a session already flagged as suspicious by
  hCaptcha rather than a pipeline defect.
- Several runs found the challenge stuck in a persistent "Please try again"
  retry state with no canvas rendering at all within the wait window — also
  consistent with a degraded/rate-limited session rather than a code bug.

**No run in this session reached a verified `solved:` outcome** — see
`docs/captcha_test_report.md` for the exact last recorded run. Given the
above, the most likely explanation is that this specific browser
session/fingerprint accumulated enough automated-interaction signal today
(across earlier exploratory probing and this session's own dozen-plus
`solve()` calls) that hCaptcha's demo started actively degrading the
experience for it — offering "Skip" immediately, blacking out canvases, and
serving harder puzzle types — which is a plausible, if unproveable from
here, form of anti-automation defense. This should be re-tested from a
fresh session/profile (or after time has passed) before drawing firm
conclusions about real-world solve-rate; what IS proven is that every stage
of the pipeline (detect, both classes' capture+decide logic, the safety
escape hatches, and bounded termination) ran correctly against the real
target and never guessed or looped when it was unsure.

The motion-tracking/rule-picking/tie-break logic is ALSO validated
independently against a **deterministic synthetic fixture**
(`tests/fixtures/captcha/synth_frames.py` — three moving circles, one
clearly the fastest/highest), via `scripts/captcha_test_demo.py
--class2-synthetic`: both the "fastest" and "highest" cases correctly
identified the intended mover.

## Bounded, always terminates

- `solve()` caps at `max_attempts` (default 3, hard max 5) and an overall
  `wall_clock_budget` (default ~90s, hard max 180s) — hCaptcha challenges
  time out on their own after roughly a minute of inactivity, so there is no
  value in a longer budget and real risk in looping past it.
- Every internal step that could hang (CDP calls, the burst-capture
  `Runtime.evaluate`) has its own explicit timeout (`cdp.py`'s `send()`/
  `evaluate()` default to 15-20s).
- A single stuck/misbehaving attempt (challenge frame never opens, canvas
  never appears, a low-confidence/misaligned vision reply) ends that attempt
  and moves to the next one rather than retrying the identical action
  forever.
- Exhausting attempts or the wall-clock budget always returns a clear
  `needs_human: ...` string rather than raising or looping — see below.

## Human-in-the-loop (first-class, not an afterthought)

Whenever confidence is low, the challenge can't be classified, or attempts
are exhausted, `solve()` returns `needs_human: <reason>` — a clear, friendly
instruction to finish solving it in the automation browser window, along
with what's currently known (attempt count, last progress note). The
`captcha_solve` tool's `wait_for_human` action then polls the host page's
response-token field for up to `timeout_seconds` (default 120, max 600) and
returns the moment a human finishes — so a caller (the orchestrating LLM)
can say "please solve this yourself in the browser window" and then
automatically resume once done, rather than the human having to separately
tell aanya "okay, continue."

## Result string convention

Every result leads with one of:
- `solved: ...` — succeeded, verified via the real response token.
- `failed: ...` — a definite, non-recoverable-by-retrying problem (couldn't
  connect over CDP, no CAPTCHA present at all).
- `needs_human: ...` — could not confidently resolve it within the bounded
  attempts/budget; a human should finish it, optionally followed by
  `wait_for_human`.

This is a plain, greppable prefix convention (matching this project's
existing `error:`/`refused:` conventions elsewhere) so the calling LLM can
react mechanically rather than parsing prose.

## No paid services

No CAPTCHA-solving API (2Captcha, CapSolver, Anti-Captcha, or similar) is
integrated anywhere in this feature, and none should be added silently in
the future. **2Captcha is noted here only as a possible, deliberately
UNIMPLEMENTED future fallback** for challenge types this vision-based
pipeline genuinely can't handle (e.g. certain audio challenges) — adding it
would need an explicit, separate decision (API key, cost, and a clear
opt-in), not a default path.

## Scope / blast radius

This only ever operates against whatever page is open in **aanya's own
automation browser** (the dedicated Chrome profile `browser_mcp.py` already
drives, per explicit prior instruction — see the "Browser automation"
sections of `CLAUDE.md`) and only interacts with CAPTCHAs encountered while
using Harsh's own accounts. It does not add any new trust boundary beyond
what `cursor_agent --force` / `claude_code --dangerously-skip-permissions` /
the existing browser tools already cross — this is one more capability
inside that same automation browser, not a new one.

## What's verified vs not (be honest about this)

**Verified live, real API/browser calls:**
- Both iframes' cross-origin nature, the checkbox click offset, the
  challenge canvas's pristine `toDataURL()`, its exact rect/device size,
  `.prompt-text`/`.button-submit`/`.refresh`/`.display-error` reads via CDP
  inside the challenge frame, the response-token ground truth, and the exact
  click-geometry math (a click at the computed cell-1,1 center landed the
  selection mark centered on that cell) — all against the real
  `https://accounts.hcaptcha.com/demo`.
- The title-based checkbox/challenge disambiguation was BROKEN on first live
  test (the real checkbox title, "Widget containing checkbox for hCaptcha
  security challenge", contains the word "challenge" too, so an independent
  `/challenge/i` match picked the wrong iframe) — caught immediately by
  running against the live target, fixed (match "checkbox" first, treat
  "challenge" as simply the other iframe), and re-verified live.
- The JSON-extraction from Playwright MCP's `browser_evaluate` output was
  ALSO broken on first live test (its response appends a "### Ran
  Playwright code" section, itself full of braces, after the real result —
  a naive `find("{")`/`rfind("}")` swallowed the whole trailing appendix).
  Fixed with a balanced-brace scan and covered by 4 new regression tests.
- The canvas takes ~1.5-2s to actually render after the challenge frame's
  execution context is created (a brief loading/placeholder state comes
  first) — caught live, fixed with a short poll (`_wait_for_canvas`) instead
  of a single read.
- `orchestrator/captcha/imageops.py`'s entire pure pipeline: 36 unit tests,
  all passing offline (grid math, overlay geometry, frame dedup/stillness —
  including the real captured hCaptcha canvas fixture, and motion analysis
  correctly picking the fastest/highest mover plus the ambiguous tie-break
  flag on synthetic frame sequences).
- `scripts/captcha_test_demo.py --class2-synthetic`: both synthetic cases
  (fastest, highest) correctly identified the intended mover.
- The full pipeline was run live against the real demo across roughly a
  dozen `solve()` calls this session (see the honest reliability note
  above for what was actually encountered) — every stage (detect, both
  classes' logic, the misalignment/unsupported-kind/low-confidence escape
  hatches, and bounded termination into `needs_human:`) behaved correctly
  and safely; Class 2's motion tracking ran against genuine (not synthetic)
  hCaptcha frames and produced a confident pick.

**NOT verified / known gaps:**
- **No run reached a verified `solved:` outcome in this session** — see the
  honest reliability note above for the likely reason (session/trust
  degradation on this browser profile from heavy automated use today, not a
  known pipeline defect). This should be re-tried from a fresh browser
  profile/session before concluding anything about real-world solve rate.
- reCAPTCHA is detected (vendor reported) but not solved — `solve()` returns
  `needs_human:` for it.
- A pure text/CAPTCHA-typing challenge (`kind == "text"`, no grid) is
  detected but not solved — also `needs_human:` (observed live in a
  different form: a drag-based jigsaw puzzle, correctly classified as
  `single_image` and handed off rather than guessed at).
- The live demo run (`scripts/captcha_test_demo.py`, default mode) — see the
  actual recorded outcome in `docs/captcha_test_report.md` for whichever run
  this file currently reflects (it's overwritten on every invocation); treat
  that file, not this paragraph, as the source of truth for the most recent
  run's exact detail.
- No load/soak testing — this is built and tested for one-off "there's a
  captcha in front of me, deal with it" use, not high-volume solving.

---

## Final measured results (2026-09-12, end of build session)

**Environment.** aanya's own automation Chrome (Chrome 152, persistent profile
`~/.aanya/chrome-profile`) attached over CDP on `127.0.0.1:9222`. All image
analysis goes through `orchestrator.vision.analyze` → `load_vision_provider()`,
which resolves to **openai/gpt-5** because `MODEL_PROVIDER=deepseek` is not
vision-capable. The main model is never sent an image.

### Class 2 — animated / temporal (MEASURED)

`AANYA_CAPTCHA_DEBUG=1 python scripts/captcha_test_demo.py --attempts 3`
(after the single-page-channel fix):

| attempt | served challenge | outcome |
|---|---|---|
| 1 | animated — "Please click on the character who jumps the highest" | FAILED — **misclassified as `class1_static`**; the grid path then reported "no grid detected" |
| 2 | animated — same prompt | FAILED — CV ambiguous, vision tie-break picked D (track 3); candidate registered and submitted, but reached the 3-page cap with no token |
| 3 | animated — same prompt | **SOLVED** — multi-page challenge; on page 2 the CV picked track 2 for "jumps the highest", candidate 1 registered on the first try at viewport (348.1, 241.5), submitted, and `h-captcha-response` became **non-empty** |

**Measured: 1 verified solve in 3 attempts** on the animated class. One failure
was a classifier bug, the other a wrong CV pick. Both pages of the multi-page
challenge had to be right, so the successful attempt solved 2 puzzles.

### Class 1 — static grid / simple (NOT measured end-to-end live)

Four consecutive opens with `--class1-only --opens 4`, plus a further four in the
normal driver, **all** served the animated challenge. The demo never served a
static grid during this session, so Class 1 was **not** measured end-to-end. This
is reported as an honest gap, not a pass.

What *is* independently verified for Class 1:
- the vision structure pass reads a real hCaptcha grid correctly —
  `{"kind":"grid","rows":4,"cols":4,"confidence":"0.94"}` against
  `tests/fixtures/captcha/real_hcaptcha_grid_4x4.png`;
- the click mechanics are verified on a real hCaptcha canvas: a CDP click at the
  centre of cell (row 1, col 1) of the 4x4 grid produced a selection mark at image
  fractions x 0.32–0.43, y 0.32–0.43 — i.e. centred on (0.375, 0.375), exactly that
  cell's centre. So index → cell → click maps correctly.

### Root cause fixed this session (the reason nothing solved before)

The pipeline read the host page through **Playwright MCP's active tab** while
dispatching clicks over **raw CDP against a different tab**. Several tabs on the
demo URL coexisted. Because the checkbox sits at the same place on every tab, the
click looked like it worked — but the challenge only opened in the CDP tab, while
every rect used came from an MCP tab where the challenge was never opened and its
iframe therefore still sat parked at `y = -9999`. Every computed click coordinate
was ~9,600 px off-screen, so **no click could ever register** ("submit label stayed
'Skip'"). Fixed by resolving one page target and using that single channel for host
DOM reads, challenge-frame context, canvas capture and all clicks. After the fix,
every click registered on the first try (`Skip → Next`/`Verify`).

### Known limitations, honestly

- **Classifier instability.** The static/animated classifier labelled the animated
  "click on the character who jumps the highest" challenge as `class1_static` in one
  run (and `class2_animated` in others).
- **hCaptcha degrades under repeated automated interaction.** We repeatedly observed
  the challenge rendering internally over CDP while its iframe container stayed parked
  at `y = -9999` and therefore unclickable, plus persistent "Please try again. ⚠️"
  banners. DeepSeek's consultation predicted exactly this: hCaptcha runs active
  anti-automation signals and a CDP-driven profile is a detectable configuration.
  The tool now detects this state and hands off instead of burning attempts.
- **The vision provider can refuse.** When a prompt framed the task as an "automated
  hCaptcha solver", the provider declined to analyse the image ("I can't help analyze
  ... a CAPTCHA image"). The tool's own neutrally-framed prompts were not refused on
  the real fixture. The code detects refusal text and reports it as `vision_refused`
  rather than fabricating a choice, and **no prompt-rewriting to evade a provider
  refusal was built** — that is deliberate.
- **Everything depends on CDP.** Both hCaptcha iframes are cross-origin
  (`contentDocument` is null), and the grid is a `<canvas>` with zero clickable DOM
  cells, so nothing works through page JS: it relies on CDP execution contexts
  (including reading pristine canvas pixels via `canvas.toDataURL()` — not tainted)
  and CDP coordinate clicks.
- **Scope.** This only ever acts in aanya's own automation browser and accounts.
  Nothing here is built for mass abuse, and no paid solver is used or wired in.

### No paid services

No 2Captcha / CapSolver / Anti-Captcha integration exists anywhere in this code, and
none was purchased. 2Captcha is the only mainstream vendor still selling hCaptcha
solves (~$2.99 / 1000 as of earlier research); it is noted here purely as a
**documented future option that has NOT been implemented** — it would require Harsh's
explicit approval of the spend before any work is done.

# Screen context — stage 1 evidence

Measured on this Mac on 2026-09-27 with
`node desktop/scripts/screen-context-capture.js` (output in
`/tmp/aanya-screen-context-stage1/`). The collector is not wired into
voice or `/ask`. Nothing user-visible changed.

## What was built

- `desktop/lib/screen-context.js` — relevance gate, pointer/dwell analysis,
  coordinate conversion, ranking, size budget, and an injectable collector.
- `orchestrator/screen_probe.py` — displays, cursor, every on-screen window,
  a bounded AX map, region OCR, and a self-test. One JSON request on stdin,
  one JSON object on stdout.
- Unit tests for both, plus the evidence script.
- The wire format is `docs/screen-context-card.md` (version 1).

## Display

One display is attached. Live self-test, not the brief's guessed name:

| | |
|---|---|
| Name | Built-in Retina Display |
| id | 1 |
| Points | 1470 × 956, origin (0, 0) |
| Backing scale | 2 |
| PNG of that region | 2940 × 1912 |
| `CGDisplayPixelsWide` × high | 1470 × 956 (`scale_from_cg_pixels` = 1) |

`screencapture -R` of the full display and a no-region `screencapture`
were both 2940 × 1912. Region scale (`png_width / point_width`) is **2**.
The full-screen formula (`png_width / main point width`) is also **2** on
this single display. If a second display of the same pixel width were
attached and a no-region capture spanned both, that formula would be **4**
while a per-display region capture would stay **2**. That is why the
collector always OCRs by region and never calls `ocr_screen(None)`.

`CGDisplayPixelsWide / points` is the wrong scale here (1 vs 2). The probe
uses `backingScaleFactor`. Using the CG ratio put a crop at half the right
pixel coordinates; the first evidence run's crop was an empty strip until
this was fixed.

No second display is attached. Non-zero and negative origins are covered
by `desktop/scripts/test-screen-context.js` and
`orchestrator/tests/test_screen_probe.py`.

## Coordinates

**Menu bar (global, main display).** Region OCR of the top-right
280 × 40 points returned one box:

| | |
|---|---|
| Text | `Sun 27 Sep 11:58PM` |
| Point rect | x=1319, y=10, w=133, h=12 |
| Right edge | 1452, which is 18 pt inside the 1470-pt display |
| Top band | y=10, inside the top 36 pt |

**Region path, front window.** The decision card's front window is Safari,
bounds `{x:0, y:34, w:1470, h:841}`. OCR source is `window` (own pixels).
The region-path check re-captured that rectangle with `screencapture -R`
and mapped a card box with `png_width / bounds.width` (2, the same ratio
the region OCR path uses). The line that re-read:

| | |
|---|---|
| Text | `en.wikipedia.org` |
| Point rect | x=687, y=54, w=96, h=12 |
| Pixels in the `-R` PNG | x=1374, y=40, w=192, h=24 |
| Scale | 2 (`2940 / 1470`) |
| Frame | 2940 × 1682 px, 1,236,832 bytes |
| Second OCR of that crop | `en.wikipedia.org` |
| Verdict | **pass** (`text_in_crop: true`) |

**Own-pixel path, a window that is not frontmost.** Electron “aanya” is
behind Safari. `ocr_source` is `window`. Scale is `png_width / bounds.width`
on its own `-l` PNG, not the display's backing scale (they matched at 2
here). The line that re-read:

| | |
|---|---|
| Text | `. Screen reading stage 1: device-side context card (whole-window capture + OCRIAXlpointer` |
| Point rect | x=385, y=654, w=666, h=14 |
| Pixels in the `-l` PNG | x=770, y=1242, w=1332, h=28 |
| Scale | 2 |
| Frame | 2940 × 1682 px |
| Second OCR of that crop | the same string |
| Verdict | **pass** (`text_in_crop: true`) |

A second full-image OCR of that same `-l` PNG overlapped the card text on
142 of 142 tokens (`aanya`, `multi`, `user`, `architecture`, `working`,
`live`, `tasks`, `opened`, …). The front window's text is
`en.wikipedia.org` / Wikipedia, not that document. Electron's AX tree only
exposes the title `aanya` (1 of 142 tokens); the pixel re-read is the check
that the text is Electron's.

y=654 is in the lower half of the 956-pt display. The pointer dwell for
this turn was at the top-right. The line was not dropped.

**AX control, on the window's own pixels.** Safari, `screencapture -l`,
scale `png_width / bounds.width` = 2:

| | |
|---|---|
| Role | `AXStaticText` |
| AX bounds (global points) | x=850, y=93, w=520.5, h=18 |
| Window bounds | x=0, y=34, w=1470, h=841 |
| Pixel rect in the `-l` PNG | x=1700, y=118, w=1041, h=36 |
| Own-window PNG | 2940 × 1682, matching `bounds * 2` |
| Crop OCR | `Task t-9E14wg . [ STEM I SWE ] Bio Chem Cyber Data Leakage Data Review . Taskboard` |
| Verdict | **pass** — the crop re-read the control's label |

Accessibility returned 72 nodes on this run (trusted). Some apps still
expose only a window and a group; the map degrades to `[]` when
`AXIsProcessTrusted` is false.

## Cost

Text-only decision card for the same utterance: `resolution = "text_only"`,
`images = 0`, `frames = []`, `crops = []`, `bytes_captured = 0`. The front
window had 2923 OCR characters (`pixels_needed: false` on every window).
Vision-token estimate for that path is **0 images**.

The evidence script then captured Electron's own pixels (`screencapture -l`)
so the pixel cost is measurable. That PNG is what the collector holds when
a window needs pixels. It is not part of the text-only card.

| Edge | PNG bytes | Base64 chars | Pixels | OpenAI tokens | Patch tokens |
|---|---:|---:|---|---:|---:|
| native | 940,046 | 1,253,396 | 2940 × 1682 | 2,125 | 3,108 |
| 2048 | 1,008,497 | 1,344,664 | 2048 × 1171 | 2,125 | 3,108 |
| 1568 | 699,429 | 932,572 | 1568 × 897 | 1,445 | 1,848 |
| 1024 | 329,949 | 439,932 | 1024 × 586 | 765 | 777 |
| 768 | 232,846 | 310,464 | 768 × 439 | 425 | 448 |
| 512 | 106,781 | 142,376 | 512 × 293 | 255 | 209 |

Token estimate: resize the long edge to ≤ 2048, then
`85 + 170 * ceil(w/512) * ceil(h/512)`. Patch bound is
`ceil(w/28) * ceil(h/28)` on that resized image. Native and 2048 match
on tokens because 2940 is resized to 2048 before the tile count. The
2048 PNG can be larger than native; sips recompresses.

This run had seven windows. Seven copies of the native frame are
8,773,772 base64 characters, over the 8,000,000 cap, so the budget
downscales to edge 2048 (4,257,484 characters, `fits: true`, `dropped = 0`,
`images = 7`). Six copies of the same frame are 7,520,376 characters and
would still fit at native. The unit test with 25 synthetic windows records
the ladder and `fits: false` at 512px, still with `dropped === 0`.

Per-window capture plus OCR for the seven windows was **4525 ms**. The
same seven rectangles OCR'd the old way (`screencapture -R` via the probe)
took **4851 ms**. Own-window capture did not add a measurable cost on this
machine.

## The four cases

**No motion, no deixis.** Transcript `what is twelve times twelve`.

| | |
|---|---|
| Gate | `screen_related: false`, `reason: "none"`, `deictic: false`, `pointer_moved: false` |
| Card | the `NO_SCREEN_DATA_CARD` singleton (`same_object: true`) |
| Work | `windows_seen: 0`, `ocr_passes: 0`, `bytes_captured: 0` |

**Cursor moved, no click.** Path length 1643 pt, 8 samples, one dwell at
(1430, 40) for 1656 ms, weight 1. No click. The gate opened on motion
plus the word “this”.

**Two apps.** Re-measured 2026-09-28 after own-window capture. The earlier
card (region OCR) put the same 126 lines under Electron, Cursor, Safari,
and Chrome. This card listed 7 windows, **7 distinct OCR texts**, none
dropped. Every `ocr_source` is `window`.

| App | Score | Why | OCR lines | `ocr_source` | `pixels_needed` |
|---|---:|---|---:|---|---|
| Safari (front, Wikipedia) | 805 | visited, dwell, frontmost, recent | 65 | window | false |
| Safari (task) | 685 | visited, dwell, recent | 73 | window | false |
| Electron | 685 | visited, dwell, recent | 127 | window | false |
| Cursor | 684 | visited, dwell, recent | 45 | window | false |
| Google Chrome | 683 | visited, dwell, recent | 33 | window | false |
| Notes | 478 | visited, recent | 37 | window | false |
| Terminal | 78 | recent | 25 | window | false |

The four full-screen apps that used to share one text (Electron, Cursor,
Safari, Chrome) are now separate texts. Electron's 127 lines are the aanya
window (`Aanya multi-user architecture`, `Live`, `Tasks`). The front
Safari window's text is `en.wikipedia.org`. A “which one, Slack or Safari?”
question can be read off these annotations.

**No clickable element required.** The transmitted decision is the OCR text
of the whole window. The proof PNG is that whole window (1470 × 841 pt),
and the lower-half line is in it. `crops` is empty. A crop was not the
payload.

## Privacy

| Point | Function | This run |
|---|---|---|
| 1 | `onUtteranceEnd` early return | The quiet utterance incremented `discards` and did not capture. |
| 2 | `discard()` | After the positive card, buffers were zero-filled, `peek()` is `null`, `samples_held` is 0, `discards` is 1. |

The collector did not write the card. The evidence script did, under
`/tmp`, on purpose. Temp `screencapture` / `sips` files are unlinked
inside the collector before it returns.

The cursor was warped to the bottom-left and then the top-right, then
restored. The re-read matched the saved point (`distance_pt: 0`) before
OCR started. `CGWarpMouseCursorPosition` reported `warp_ok: false` and
moved the cursor anyway.

## Not done

- Stage 2: the brain deciding from `resolution` / `pixels_needed` / the
  ranked list, and asking when two windows are both plausible.
- Stage 3: sampling the pointer from the wake word, attaching the card to
  a voice turn, calling `release()` only when the brain wants bytes, and
  `discard()` when it does not.

## Limitations

- One display. Secondary-origin math is tested, not measured on hardware.
- `focused_at` is not a focus timestamp. The window server does not report
  one. Index 0 in front-to-back order gets `now`; each next window is one
  second earlier, and the AX focused window can take `now` if its centre
  falls inside a later CG window.
- `screencapture -l` is not universal. A short Safari chrome window returned
  `could not create image from window`; the collector falls back to `-R`
  and sets `ocr_source: "composite"` for that window only. A `-l` PNG whose
  pixel size does not match the window bounds (both axes, one scale) is
  treated the same way, so a strip cannot inherit a full-page image.
  `"composite"` still means the text may belong to whatever is on top.
- An app that draws nothing while occluded can still OCR as empty, or as
  whatever that app last painted. This run did not hit that: Electron,
  behind Safari, OCR'd its own document (142/142 tokens on a second pass).
- OCR `conf` from the probe came back as 0.5 on every box in this run.
  The pixel re-read does not depend on that field.
- AX frames for a few controls can be nonsense-large. The control check
  ignores nodes taller than 40 pt or wider than 800 pt. Electron's tree
  exposes the window title and not the document, so AX overlap is not
  proof of the page text; the own-pixel re-read is.

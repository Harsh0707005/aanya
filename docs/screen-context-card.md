# Screen context card — wire format v1

Normative spec for the device-side context card. Stage 1 builds and
measures the card. It is not attached to a voice turn or to `/ask`.

Constants live in `desktop/lib/screen-context.js`. Capture size limits
(`MAX_B64_CHARS`, `CAP_EDGES`) are imported from `desktop/lib/device-media.js`
and are not redefined here.

## Version

`v` is `1` (`CONTEXT_CARD_VERSION`). A reader that does not know `v` must
ignore the card.

## Coordinate space

One global space, top-left origin, **screen points**:

| Source | Unit |
|---|---|
| Electron `screen.getCursorScreenPoint()` / `getAllDisplays().bounds` | global points |
| `CGWindow` bounds, AX frames | global points |
| `screencapture -R x,y,w,h` | **input is points**; the PNG is physical pixels at the display backing scale |
| `sips` crop / `-Z` | pixels of that PNG |
| `ocr_screen(region)` boxes | global points (the probe always passes a region) |
| Card `pointer` samples, window `bounds`, OCR boxes, AX `bounds` | global points |
| `pointsToPixels` / `pixel_rect_*` | pixels, origin at the display's or window's top-left |

`display.scale` is `NSScreen.backingScaleFactor`, not
`CGDisplayPixelsWide / point width`. On this Mac those disagree: CG reports
1470×956 (ratio 1) while a `screencapture -R` of the same 1470×956-point
display is 2940×1912 (scale 2). Pixel crops use the backing scale.

A secondary display's `bounds.x` / `bounds.y` may be non-zero or negative.
`toDisplayLocal` subtracts that origin; `toGlobal` adds it back. Integer
points round-trip exactly. `pointsToPixels` converts to display-local
**first**, then multiplies by `scale`, so the secondary display's top-left
is pixel (0, 0), not `global * scale`.

`ocr_screen(None)` captures the full main display and divides pixel width
by `CGMainDisplayID`'s point width. That ratio is the main display only.
The same call **with** a point region uses `image_width / region_width` and
is display-agnostic. The collector always OCRs by region (per window). It
never calls `ocr_screen(None)`.

Edges are half-open on the right and bottom, so a point on a shared edge
belongs to the display on the right or below. A point outside every display
is `displayForPoint → null`.

## Relevance gate

Screen data is attached only when positively indicated:

- the transcript matches a deictic word or phrase, **or**
- the pointer moved during the capture window (wake through the end of the
  user's utterance, plus `pre_wake_ms`, default 3000).

`screen_related = deictic OR pointer_moved`. A dwell counts only together
with motion (`pointer_dwelled` implies `moved`). A cursor that never moved
does not open the gate.

Deixis is recall-biased. Any listed word counts, including a grammatical
"this" / "that". Phrases are matched first and consume their span.

| Kind | Patterns |
|---|---|
| Phrases | `on screen`, `on-screen`, `this page` |
| Words | these, those, this, that, here, there, look, see, click, select |

`reason` is `none`, `deictic`, `pointer_motion`, or `deictic+pointer_motion`.

When `screen_related` is false the card **is** `NO_SCREEN_DATA_CARD` (the
same frozen object). The collector does not enumerate, capture, or OCR.
That is discard point 1 (`onUtteranceEnd`, the early return).

```json
{
  "v": 1,
  "kind": "screen_context",
  "screen_related": false,
  "resolution": "none",
  "windows": [],
  "frames": [],
  "crops": [],
  "budget": {
    "max_b64_chars": 0,
    "total_b64_chars": 0,
    "images": 0,
    "dropped": 0,
    "fits": true,
    "edge": null,
    "degrade_steps": []
  }
}
```

## What a positive card carries

```json
{
  "v": 1,
  "kind": "screen_context",
  "screen_related": true,
  "resolution": "text_only | native | downscaled | over_budget",
  "reason": "deictic+pointer_motion",
  "captured_at_ms": 0,
  "displays": [
    {
      "id": 1,
      "name": "Built-in Retina Display",
      "main": true,
      "bounds": { "x": 0, "y": 0, "w": 1470, "h": 956 },
      "scale": 2,
      "pixels": { "w": 2940, "h": 1912 }
    }
  ],
  "cursor": { "x": 0, "y": 0, "display_id": 1 },
  "pointer": {
    "moved": true,
    "path_length": 0,
    "sample_count": 0,
    "max_speed_pt_per_s": 0,
    "dwells": [{ "x": 0, "y": 0, "ms": 0, "weight": 0, "display_id": 1 }],
    "visited": [],
    "clicks": 0,
    "samples": [{ "x": 0, "y": 0, "t_ms": -1200, "display_id": 1, "click": false }],
    "trail_bbox": { "x": 0, "y": 0, "w": 0, "h": 0 },
    "enclosure": [{ "x": 0, "y": 0 }, { "x": 10, "y": 0 }, { "x": 0, "y": 10 }]
  },
  "windows": [],
  "frames": [],
  "crops": [],
  "budget": {}
}
```

Each window:

| Field | Meaning |
|---|---|
| `window_id`, `pid`, `app`, `title`, `layer`, `display_id` | from the window server |
| `bounds` | global points |
| `frontmost` | exactly one window: the first layer-0 window of the frontmost app |
| `focused_at` | synthetic recency, not a wall-clock focus time (see the report) |
| `score`, `why` | additive rank; `why` names the signals that fired |
| `dwell_weight`, `pointer_visits` | from the pointer path |
| `ocr` | `[{text,x,y,w,h,cx,cy,conf}]` in global points. Mapped with `png_width / bounds.width` for that capture, not a hardcoded Retina factor. |
| `ocr_source` | `"window"` or `"composite"` or `null`. `"window"` means the text was read from `screencapture -x -o -l <window_id>` (that window's own pixels, shadow omitted). `"composite"` means `-l` failed, returned an empty file, or the PNG's pixel size did not match the window bounds, and the collector fell back to `-R` of those bounds. `"composite"` means the text may belong to whatever is on top in that rectangle. `null` means both captures failed for this window; the rest of the card is still returned. |
| `ax` | `[{role,title,description,value,bounds}]`, or `[]` when Accessibility is not trusted |
| `pixels_needed` | true only when OCR chars `< 40` **and** labeled AX nodes `< 3` |
| `coverage` | `ocr_chars`, `ax_nodes`, `ax_labeled`, `ocr_area_ratio` |

There is no cap on how many windows are listed. Rank order:

1. Named in the utterance — 1000 per shared token (lowercase alphanumeric
   tokens of length ≥ 3, stopwords removed, exact token overlap, not a
   substring).
2. Cursor visited the window — 400, plus `300 * dwell_weight` when a dwell
   lies inside it.
3. Frontmost — 120.
4. Recently focused — up to 80, half-life 120s on `focused_at`.

Tie-break: larger area, then smaller `window_id`.

Dwell weight is `min(1, duration_ms / (4 * dwell_min_ms))` with
`dwell_min_ms = 400`. At the threshold, weight is 0.25. At 1600ms and
above, weight is 1. A dwell is a cluster that stays within 24 points of
its running centroid for at least 400ms. `moved` requires path length
greater than 8 points and at least two samples.

## Pixels are optional, and a crop is never the only image

`resolution` is `text_only` when every window has `pixels_needed: false`.
Then `frames` is `[]`, `crops` is `[]`, and `budget.images` is 0. No image
bytes are produced.

If any window needs pixels, the collector keeps the PNG it already captured for OCR (it does not take a second shot) and then runs the budget. Each held frame has `pixels_source`: `"window"` or `"composite"`, the same value as that window's `ocr_source`. When a pointer trail was sampled, that PNG is burned with the trail before it is stored (the same one continuous smoothed stroke the live overlay draws, so the two always match). The burn includes the pre-wake lineup, which the live overlay deliberately never shows. A crop is
added only when full frames exist **and** either the pointer dwelled and
the transcript is deictic, or a click was sampled. The crop rect is the
trail's bounding box (`pointer.trail_bbox`), padded by 24 points and at
least 160×120, centred on that box. With no trail, it falls back to the
first dwell expanded to 160×120 (80 points left of the dwell, 60 above).
It is marked `kind: "crop"`, `additive: true`,
`pixels_source: "composite"` (a crop is always `-R`).
An empty `frames` array never carries a crop.

`pointer.trail_bbox` is `{x, y, w, h}` in screen points covering every
sample, or the key is omitted when there are no samples. `pointer.enclosure`
is an ordered polygon of the interior the path closed around (the user
came back near the start of a gesture that encloses a real area), or the
key is omitted. `v` stays 1. The frozen no-screen card is unchanged and
has neither field.

## Budget

`budget.dropped` is always 0. If the sum of per-image base64 lengths
(`b64Len` from `device-media.js`) exceeds `MAX_B64_CHARS` (8_000_000), the
plan walks `CAP_EDGES` (`2048, 1568, 1024, 768, 512`) and records each step
in `degrade_steps`. The first step that fits is used (`resolution:
"downscaled"`, `edge` set). If 512px still does not fit, `resolution` is
`over_budget`, `fits` is false, and every window is still listed.

`estimateVisionTokens(width, height)` resizes the long edge to ≤ 2048,
then `openai_tokens = 85 + 170 * ceil(w/512) * ceil(h/512)`. `patch_tokens`
is `ceil(w/28) * ceil(h/28)` on that same resized image. This is an
estimate for comparison, not a provider bill.

## Privacy

The card is built in memory. The collector never writes it to disk.
`screencapture` and `sips` use a temp file that is unlinked before the
function returns.

| Point | Where | What happens |
|---|---|---|
| 1 | `onUtteranceEnd`, when the gate is false | Return `NO_SCREEN_DATA_CARD`. Do not enumerate, capture, or OCR. |
| 2 | `discard()` | Zero-fill every held frame `Buffer`, drop the card and the pre-wake ring. Idempotent. |

`release()` is the only call that base64-encodes frames. `release()` with
no arguments encodes every held buffer (including a crop). `release(windowIds)`
encodes only those window ids, so a `need_frames` resubmit sends the windows
the brain named and not the rest. Voice mode calls `release(windowIds)` only
after `need_frames`, then `discard()` on every path.

Held frames are capped at one buffer per window plus at most one crop, and
at `MAX_HELD_BYTES` (64 MiB). That is about sixty full-window Retina PNGs,
above the ~7 windows measured here. RAM pressure downscales along `CAP_EDGES`
and never drops a window from the card. A sampler tick zero-fills anything
still held after `HELD_TTL_MS` (120s), which covers a wake word with no
command.

## Trimmed example (this Mac, 2026-09-27)

Decision card for “what does this say at the bottom left?”. The pointer
had dwelled at the top-right. Resolution is text-only: 2923 OCR characters
on the front window, so no image is attached. One OCR line from the lower
half is shown; the other lines are omitted here.

```json
{
  "v": 1,
  "kind": "screen_context",
  "screen_related": true,
  "resolution": "text_only",
  "reason": "deictic+pointer_motion",
  "windows": [
    {
      "window_id": 7116,
      "app": "Electron",
      "title": "aanya",
      "frontmost": true,
      "bounds": { "x": 0, "y": 33, "w": 1470, "h": 841 },
      "score": 899.9,
      "why": ["visited", "dwell", "frontmost", "recent"],
      "pixels_needed": false,
      "ocr_source": "window",
      "coverage": {
        "ocr_chars": 2923,
        "ax_nodes": 4,
        "ax_labeled": 1,
        "ocr_area_ratio": 0.179
      },
      "ocr": [
        {
          "text": ". Screen reading stage 1: device-side context card (whole-window capture + …)",
          "x": 385,
          "y": 654,
          "w": 666,
          "h": 14,
          "conf": 0.5
        }
      ]
    }
  ],
  "frames": [],
  "crops": [],
  "pointer": {
    "moved": true,
    "path_length": 1643,
    "dwells": [{ "x": 1430, "y": 40, "ms": 1656, "weight": 1, "display_id": 1 }]
  },
  "budget": {
    "resolution": "text_only",
    "images": 0,
    "dropped": 0,
    "total_b64_chars": 0,
    "fits": true
  }
}
```

Six windows were on the card when this example was first measured
(Electron, Cursor, Safari, Chrome, Terminal, Notes). A later run listed
seven, each with its own `ocr_source: "window"` text. Only one window is
shown above. Numbers are from
`/tmp/aanya-screen-context-stage1/measurements.json`.

## What stage 2 and stage 3 consume

Stage 2 (brain) reads `screen_related`, `resolution`, `windows[].pixels_needed`,
`windows[].ocr_source`, `coverage`, and the ranked `why` list. `"composite"`
on a window means that window's text may be whatever was on top there, so
the brain must not treat it as that app's own words. If the text is enough
it answers without asking for bytes. If it is unsure which window, it asks
from the ranked list. It does not receive a card the gate already refused.

Stage 3 (voice only, `desktop/lib/screen-turn.js` + `voice-engine.js`) calls
`startPreWake` / `samplePointer` / `onWake` / `onUtteranceEnd`. A positive
card is attached to that same `/ask` body via `peek()` (no image bytes).
`release(windowIds)` runs only for `need_frames`, then the same text and
the same card are resubmitted once. `discard()` runs on every path.

## Snip mode

In voice mode the device now prefers a single annotated screenshot (a
`screen_snip` body field) over this card: the collector's cheap gate still
decides whether the utterance is about the screen, but nothing is OCR'd,
enumerated or read through accessibility. The card path described above
remains the fallback (`AANYA_SCREEN_MODE=card`, or when the snip fails). The
wire format, signals and settings are in `docs/screen-context-brain.md`
under "Snip mode".

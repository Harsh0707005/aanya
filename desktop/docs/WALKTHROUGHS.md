# First-run-after-update walkthroughs

A short, skippable tour that aanya shows **once**, the first time you open a
version that has something new to show you. Not on a fresh download — there is
nothing to catch up on when the version you installed is the version you have.
This is the "what's new" moment, not a product tour.

Watch it again any time from the **aanya menu → What's New…**.

## What gets shown, and to whom

`desktop/lib/walkthrough-state.js` (pure, unit-tested) owns the rule. Its state
is a small file in your app profile, `walkthrough-state.json`, not a key in
`settings.json` — it is bookkeeping about the profile, not a preference:

```json
{
  "schema": 1,
  "previousVersion": "1.0.23",
  "seen": { "1.0.23": "shown" }
}
```

| profile state | what happens |
| --- | --- |
| brand new profile (fresh download / first ever launch) | nothing is shown; the version is recorded |
| same version as last launch | nothing (or the next version's tour, if it has one) |
| updated from an older version, tour exists | shown once |
| updated, that version's tour was already shown or skipped | nothing |
| updated, but this version has no tour | nothing, no error |

Two details worth knowing:

- **"Seen" is stamped when the tour is displayed**, not when it is finished. A
  quit or crash half-way through cannot make it come back, and skipping is
  final for that version.
- **A profile that already existed is treated as an update** even when no
  version was ever recorded for it. That is what makes the very first release
  to ship a walkthrough work at all: no earlier build wrote a version down to
  compare against, so "no recorded version" alone would mean "nobody ever sees
  it". A genuinely fresh install has no profile yet, so it still shows nothing.

## Where the content lives

Authoring happens in **`website/data/release-notes.json`** — the same file that
carries the website's per-version changelog — so the version, the release notes
and the tour cannot drift apart. A tour is a `walkthrough` on the version's own
entry:

```json
"1.0.23": {
  "date": "2026-09-25",
  "kind": "feature",
  "notes": ["..."],
  "walkthrough": {
    "title": "what's new in 1.0.23",
    "steps": [
      { "id": "welcome", "title": "...", "body": "...", "placement": "center" },
      { "id": "attachments", "title": "...", "body": "...", "target": "#composer", "demo": "attachments" }
    ]
  }
}
```

A step is `{ id, title, body, target?, placement?, demo? }`:

- `target` — a css id or class in `desktop/renderer/index.html` to spotlight.
  Omit it (or set `placement: "center"`) for a step about nothing in
  particular. A target that does not exist is a release-check failure, not a
  silent no-op at runtime.
- `demo` — the name of a fabricated demonstration the renderer knows how to
  stage (currently only `attachments`). See below.
- Keep it to about six steps. The build warns past twelve.

`npm run build:walkthroughs` (from `desktop/`, and automatically before
`npm start` / `npm run build:mac`) compiles every tour into
`desktop/lib/walkthroughs.json`, which is bundled into the app and read by
`main.js`. There is no server API involved: the app ships its own content.

## Demo content

A step may stage **temporary, fabricated content in the UI** so you can see how
a feature looks. Demos are local-only, visibly labelled and never touch real
data: the `attachments` demo stages two preview chips in the composer, marked
"demo preview", and they are removed the moment the step changes or the tour
closes. Nothing is uploaded, no conversation is created or modified, and
`evaluateSend` filters demo chips out entirely — a demo can neither be sent nor
block a real send.

If a demo would need to touch real user data, do not build it that way. Stage
it in the UI instead, or leave the step out and describe the feature.

## Cutting a release: has a walkthrough, or deliberately hasn't

Every release from `"walkthroughsFrom"` in `website/data/release-notes.json`
onwards that is **user-visible** (`kind: "feature"` or `"improvement"`) must say
one of:

- a `walkthrough` object — it gets a tour, or
- `"walkthrough": "none"` — a deliberate "no tour needed for this one".

Pure maintenance and packaging releases just carry no `walkthrough` key. That
requirement is enforced by `npm run check:release`
(`desktop/scripts/check-release-walkthroughs.js`), which also fails if
`lib/walkthroughs.json` is stale or if a step points at a selector that is not
in the renderer markup. The release workflow runs it before it builds, so a
release cannot go out with an undecided walkthrough.

## Verifying it

- `npm run test:walkthroughs` — the update-only rule, the fresh-install case,
  skip-never-comes-back, corrupt state file, degraded "no walkthrough" version.
- `npm run check:release` — content and bundle consistency.
- `desktop/scripts/verify-walkthrough.js` — drives the real packaged app over
  CDP (isolated profile) and prints the decision, the rendered steps, and the
  demo cleanup. See `desktop/docs/screenshots/wt-*.png` for what it looks like
  in both themes.

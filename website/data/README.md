# Release notes

`website/data/release-notes.json` is the single canonical source of truth for per-version desktop release notes (schema 1, versions keyed newest-first). Consumed at build time by the download page; keep updates there only.

A version's first-run-after-update walkthrough (desktop app) is authored on that
version's entry too, as `walkthrough: { title, steps: [...] }` — the app bundles
it at build time (`desktop/scripts/build-walkthroughs.js`) so the version, the
notes and the tour cannot drift apart. `"walkthrough": "none"` is a deliberate
"no tour for this version". `walkthroughsFrom` marks the first version that
understands tours. See `desktop/docs/WALKTHROUGHS.md`.

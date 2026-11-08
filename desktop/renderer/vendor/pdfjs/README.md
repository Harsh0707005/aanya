# pdf.js (vendored)

`pdf.min.mjs` and `pdf.worker.min.mjs` are `pdfjs-dist@5.3.93` (`build/`), Apache-2.0 (see LICENSE),
used by `renderer/files-panel.js` to draw PDFs page by page in the files panel.

Each file starts with a 6-line polyfill for the Uint8Array hex/base64 helpers (`toHex`, `fromHex`, `toBase64`,
`fromBase64`): Electron 37's Chrome 138 lacks them; pdf.js's worker uses `toHex` for document fingerprints and
the main build uses `toBase64`. Newer pdf.js (5.4+) also needs `Map.prototype.getOrInsertComputed`, so stay on
5.3 until Electron ships Chrome 140 or newer.
Drop the polyfill once Electron ships Chrome 140 or newer.

To update: `npm i -D pdfjs-dist@<version>`, copy the two build files here, re-add the polyfill
lines, then run `node scripts/verify-files-panel-paths.js` (real app, isolated profile).

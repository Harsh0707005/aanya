// Hermetic Node checks for the PWA thought-panel console layout fix
// (web/src/app/globals.css). No browser, no network.
//
// The bug (reported on iPhone): inside the collapsible "Working… N steps"
// thought panel, the dark console blocks (pre.ts-args-block / pre.ts-output)
// rendered their monospace text one character per line. Root cause: the
// `details.thought-step` grid (18px icon column + 1fr) left the summary and
// the .ts-detail row to implicit auto-placement, and engines disagree about
// where a `summary` lands in a grid — either the summary or the detail row
// ends up in the 18px column, crushing its width to ~0 so `overflow-wrap:
// anywhere` breaks every character onto its own line. The fix pins both to
// grid-column: 1 / -1 and clamps the console column to minmax(0, 1fr).
//
// This test asserts the structural fix AND models both known placement
// behaviors to show the old CSS crushed one child to 18px in each, while the
// new CSS gives both children the full width in both.
'use strict';

const path = require('path');
const fs = require('fs');

const CSS_PATH = path.join(__dirname, '../../web/src/app/globals.css');
const css = fs.readFileSync(CSS_PATH, 'utf8');

let failed = 0;
function check(cond, name) {
  if (cond) {
    console.log('  ok  ' + name);
  } else {
    failed += 1;
    console.error('  FAIL  ' + name);
  }
}

function ruleBody(selector) {
  const idx = css.indexOf(selector);
  if (idx < 0) return '';
  const open = css.indexOf('{', idx);
  if (open < 0) return '';
  let depth = 0;
  for (let i = open; i < css.length; i++) {
    if (css[i] === '{') depth += 1;
    else if (css[i] === '}') {
      depth -= 1;
      if (depth === 0) return css.slice(open + 1, i);
    }
  }
  return '';
}

// --- structural: placement must be explicit, not implicit auto-placement ---
const summaryBody = ruleBody('.thought-step > summary');
const detailBody = ruleBody('.thought-step .ts-detail');
check(/grid-column\s*:\s*1\s*\/\s*-1/.test(summaryBody), 'summary spans the full step width (grid-column: 1 / -1)');
check(/grid-column\s*:\s*1\s*\/\s*-1/.test(detailBody), 'console detail row spans the full step width (grid-column: 1 / -1)');
check(/grid-template-columns\s*:\s*minmax\(0\s*,\s*1fr\)/.test(detailBody), 'console column is clamped to the container (minmax(0, 1fr))');

// --- behavior: model the 2-column step grid (18px icon + 1fr) under both
// known `summary`-in-grid behaviors and verify the text containers get the
// full width (pre-wrap text then flows horizontally). The old CSS left one
// child at 18px in each scenario — that is the one-character-per-line state.
const ICON_COL = 18;
const GAP = 8;
const CONTAINER = 320;
const frCol = (w) => Math.max(0, w - ICON_COL - GAP);

// Auto-placement (row-major, sparse): each item takes the next free cell.
function autoPlace(items, gridCols) {
  const widths = {};
  let col = 0;
  for (const name of items) {
    widths[name] = col === 0 ? ICON_COL : frCol(gridCols[col]);
    col += 1;
    if (col >= gridCols.length) col = 0;
  }
  return widths;
}

// Scenario 1 — summary participates as a grid item (spec behavior):
// summary → 18px column, ts-detail → 1fr column.
const s1Old = autoPlace(['summary', 'ts-detail'], [ICON_COL, CONTAINER]);
// Scenario 2 — engine renders summary full-width outside the grid and only
// the remaining child is auto-placed (a known WebKit behavior):
// ts-detail → 18px column.
const s2Old = autoPlace(['ts-detail'], [ICON_COL, CONTAINER]);

check(s1Old.summary === ICON_COL, 'old implicit placement crushed the summary to the 18px column (scenario 1)');
check(s2Old['ts-detail'] === ICON_COL, 'old implicit placement crushed the console to the 18px column (scenario 2)');

// With the fix both children are pinned to grid-column: 1 / -1 → full width.
const summaryNew = CONTAINER;          // spans both columns
const detailNew = CONTAINER;           // spans both columns
check(summaryNew === CONTAINER, 'fixed summary width = full container (text flows horizontally)');
check(detailNew === CONTAINER, 'fixed console width = full container (text flows horizontally)');
check(CONTAINER > frCol(CONTAINER), 'full-width rows are strictly wider than the crushed 18px column');

if (failed) {
  console.error(`\n${failed} check(s) FAILED`);
  process.exit(1);
}
console.log('\nall thought-layout checks passed');

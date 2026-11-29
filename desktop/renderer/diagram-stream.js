/**
 * Streaming side of drawings (see orchestrator/diagrams.py).
 *
 * While a reply streams, a ```draw block marks where a drawing goes and a
 * helper makes it. Until it is ready the text is held at that spot (the
 * placeholder shows); when it arrives it takes the block's place and the text
 * carries on. These are pure functions so the pause logic can be tested.
 */
(function (root) {
  'use strict';

  const DRAW_RE = /^[ \t]*```draw[ \t]*\n([\s\S]*?)\n[ \t]*```[ \t]*$/gm;
  const FENCED_RE = /^[ \t]*```(?:draw|flow|flowchart|graph|sequence|chart|pie|mermaid)[^\n]*\n[\s\S]*?\n[ \t]*```[ \t]*$/gm;

  /**
   * Replaces each complete draw block with its drawing (ready[n].md), removes
   * one that failed, and cuts the text just after the first block still being
   * made. Returns {text, waiting}: waiting is that block's number, or -1.
   */
  function apply(text, ready) {
    const src = String(text || '');
    ready = ready || {};
    let out = '';
    let last = 0;
    let n = 0;
    DRAW_RE.lastIndex = 0;
    let m;
    while ((m = DRAW_RE.exec(src))) {
      out += src.slice(last, m.index);
      const r = ready[n];
      if (r && r.md) out += r.md;
      else if (r && r.failed) { /* dropped */ }
      else return { text: out + m[0], waiting: n };
      last = m.index + m[0].length;
      n++;
    }
    out += src.slice(last);
    return { text: out, waiting: -1 };
  }

  /** A drawing appears whole, never half: if `pos` falls inside one, jump to its end. */
  function atomicEnd(text, pos) {
    FENCED_RE.lastIndex = 0;
    let m;
    while ((m = FENCED_RE.exec(text))) {
      const a = m.index;
      const b = m.index + m[0].length;
      if (pos > a && pos < b) return b;
      if (a >= pos) break;
    }
    return pos;
  }

  const api = { apply, atomicEnd };
  root.AanyaDiagramStream = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);

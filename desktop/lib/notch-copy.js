'use strict';

/**
 * Pure copy + device-volume helpers for the Electron notch surface.
 *
 * Shared two ways, one source of truth:
 *   - renderer/notch.html loads it as a plain <script>; it attaches window.NotchCopy
 *   - node unit tests require() it (scripts/test-notch-copy.js)
 * No DOM, no Electron, no timers — every function here is deterministic.
 *
 * WHY THE NOTCH SHOWS ONLY A FEW WORDS
 * When the surface shows text the silhouette is 321px wide (~307px line box
 * after scene padding). At a size that is actually legible (12.5px / 600) a
 * conservative 6.9px/char means a short phrase still fits on one line. The
 * notch is a glanceable indicator, not a reader: the answer is spoken by TTS
 * and listed in the main conversation view, so the surface shows a short
 * leading phrase and hard-caps it. Never a paragraph, never a second line,
 * never a scroll or a marquee. Both caps below are enforced here so the DOM
 * is never handed long text; the CSS ellipsis in notch.css is the backstop.
 */

(function () {
  /** Words kept at most. A glanceable summary on the wide panel. */
  const MAX_WORDS = 8;

  /**
   * Characters kept at most. Measured, not guessed: the 321px panel gives a
   * ~307px line box and real summaries set at 12.5px/600 SF Pro measured up to
   * a conservative 6.9 px/char, so 307/6.9 is about 44 characters. 40 leaves
   * margin, which matters because a summary that overflows would get
   * ellipsised a SECOND time by CSS — a visible double-ellipsis. (Deliberately
   * wide glyph runs, e.g. all-caps, can still exceed any character budget;
   * those are caught by the CSS ellipsis and never overflow the surface.)
   */
  const MAX_CHARS = 40;

  const ELLIPSIS = '\u2026';

  /**
   * Device output volume, 0-100, at or below which the notch warns while aanya
   * speaks. Chosen at 30%: that is the point where a normal TTS voice stops
   * carrying across a desk or over room noise, so the user genuinely may not be
   * hearing her. 0 is treated as muted outright, and an explicit volume_muted
   * flag always wins over the number.
   */
  const LOW_VOLUME_THRESHOLD = 30;

  const WARNING_TEXT = {
    muted: 'muted \u00b7 turn it up',
    low: 'volume low \u00b7 turn it up',
  };

  const LEADING_MARKERS = /^(?:[#>*\-\u2022]+\s*|\d+[.)]\s*)+/;
  const TRAILING_SOFT = /[\s,;:\-\u2013\u2014]+$/;
  const SENTENCE_END = /[.!?\u2026]/;
  // "e.g." / "i.e." / "No." must not end a sentence at 5 words.
  const ABBREV = /(?:^|\s)(?:e\.g|i\.e|etc|vs|mr|mrs|ms|dr|prof|st|no|fig|approx|dept)\.$/i;

  // ---------------------------------------------------------------- text ----

  /**
   * Only strings and finite numbers are answer text. null/undefined and junk
   * (booleans, objects, arrays) become '' so nothing like "false" or
   * "[object Object]" can ever reach the notch.
   */
  function toText(value) {
    if (typeof value === 'string') return value;
    if (typeof value === 'number' && Number.isFinite(value)) return String(value);
    return '';
  }

  function collapseWhitespace(text) {
    return toText(text).replace(/\s+/g, ' ').trim();
  }

  /** Strip the markdown-ish noise a model answer often leads with. */
  function stripMarkup(text) {
    let s = collapseWhitespace(text);
    if (!s) return '';
    s = s.replace(/```+/g, ' ');
    s = s.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1');
    s = s.replace(/\*\*/g, '').replace(/__/g, '').replace(/`/g, '');
    s = s.replace(LEADING_MARKERS, '');
    return collapseWhitespace(s);
  }

  /**
   * The first sentence, or the whole string when it never terminates.
   * A '.' only ends a sentence when followed by a space or end-of-string, so
   * "4.5" and "a.b" survive intact.
   */
  function firstSentence(text) {
    const s = toText(text);
    for (let i = 0; i < s.length; i += 1) {
      const ch = s[i];
      if (!SENTENCE_END.test(ch)) continue;
      const next = s[i + 1];
      if (next && next !== ' ') continue;
      const head = s.slice(0, i + 1);
      if (ch === '.' && ABBREV.test(head.trimEnd())) continue;
      return head.trim();
    }
    return s.trim();
  }

  /**
   * Shorten an answer to a single glanceable phrase: the leading phrase of the
   * first sentence, at most MAX_WORDS words / MAX_CHARS characters, ellipsised
   * when anything was dropped. Never returns multi-line text, never returns ''
   * for non-empty input, and always returns at most MAX_CHARS characters.
   */
  function summarize(text, opts) {
    const options = opts && typeof opts === 'object' ? opts : {};
    const maxWords = clampInt(options.maxWords, MAX_WORDS);
    const maxChars = clampInt(options.maxChars, MAX_CHARS);
    const ellipsis = maxChars > 1 ? ELLIPSIS : '';

    const clean = stripMarkup(text);
    if (!clean) return '';

    const words = firstSentence(clean).split(' ').filter(Boolean);
    if (!words.length) return '';

    let truncated = false;
    const kept = words.slice(0, maxWords);
    if (kept.length < words.length) truncated = true;

    let body = kept.join(' ').replace(TRAILING_SOFT, '');

    // Nothing was dropped by the word cap and it already fits: keep it verbatim.
    if (!truncated && body.length <= maxChars) return body;

    // Too wide for the line box: drop whole words, always leaving room for the
    // ellipsis so the ellipsised result itself still fits.
    if (body.length + ellipsis.length > maxChars) {
      truncated = true;
      const budget = Math.max(1, maxChars - ellipsis.length);
      while (kept.length > 1 && kept.join(' ').replace(TRAILING_SOFT, '').length > budget) {
        kept.pop();
      }
      body = kept.join(' ').replace(TRAILING_SOFT, '');
    }

    let out = truncated ? body + ellipsis : body;
    // Last resort: a single unbroken token can still blow the budget — this is
    // the only case allowed to clip mid-word.
    if (out.length > maxChars) {
      out = out.slice(0, Math.max(1, maxChars - ellipsis.length)) + ellipsis;
    }
    return out;
  }

  function clampInt(value, fallback) {
    const n = Number(value);
    if (!Number.isFinite(n)) return fallback;
    return Math.max(1, Math.round(n));
  }

  // -------------------------------------------------------------- volume ----

  function toVolume(value) {
    if (value === null || value === undefined || value === '') return null;
    const n = Number(value);
    if (!Number.isFinite(n)) return null;
    return Math.max(0, Math.min(100, Math.round(n)));
  }

  function toMuted(value) {
    if (typeof value === 'boolean') return value;
    if (value === 0 || value === 1) return value === 1;
    if (value === 'true') return true;
    if (value === 'false') return false;
    return null;
  }

  /**
   * Pull the volume fields off ONE object. Keys that are ABSENT stay undefined
   * (we learned nothing); keys that are present but unusable normalise to null
   * (we were told it is unknown). That distinction matters — see combineVolume.
   *
   * @returns {{system_volume: number|null|undefined, volume_muted: boolean|null|undefined}}
   */
  function readVolume(source) {
    const out = {};
    if (source && typeof source === 'object') {
      if ('system_volume' in source) out.system_volume = toVolume(source.system_volume);
      if ('volume_muted' in source) out.volume_muted = toMuted(source.volume_muted);
    }
    return out;
  }

  /**
   * Fold a new reading into the last known one.
   * A field that was PRESENT in the new reading wins even when it is null — an
   * explicit "unknown" means stop guessing, not "keep the stale number". A field
   * that was absent leaves the previous value alone (most relay events carry no
   * volume at all and must not clear it).
   *
   * @returns {{system_volume: number|null, volume_muted: boolean|null}}
   */
  function combineVolume(prev, next) {
    const base = prev && typeof prev === 'object' ? prev : {};
    const out = {
      system_volume: toVolume(base.system_volume),
      volume_muted: toMuted(base.volume_muted),
    };
    if (next && typeof next === 'object') {
      if (next.system_volume !== undefined) out.system_volume = next.system_volume;
      if (next.volume_muted !== undefined) out.volume_muted = next.volume_muted;
    }
    return out;
  }

  /**
   * 'muted' | 'low' | 'ok' | 'unknown'.
   * Unknown is a real answer: with no reading at all the notch shows NO warning.
   */
  function volumeState(reading) {
    if (!reading || typeof reading !== 'object') return 'unknown';
    // Normalise here too, so a raw payload handed straight to this function can
    // never smuggle a non-numeric volume through as "ok" (i.e. as no warning).
    if (toMuted(reading.volume_muted) === true) return 'muted';
    const v = toVolume(reading.system_volume);
    if (v === null) return 'unknown';
    if (v <= 0) return 'muted';
    if (v <= LOW_VOLUME_THRESHOLD) return 'low';
    return 'ok';
  }

  /** @returns {{level:'muted'|'low', text:string}|null} */
  function volumeWarning(reading) {
    const state = volumeState(reading);
    if (state === 'muted' || state === 'low') {
      return { level: state, text: WARNING_TEXT[state] };
    }
    return null;
  }

  // -------------------------------------------------------------- errors ----

  /**
   * Plain-language notch copy for a failed voice step. The notch is seen by
   * people who never read a log: no status codes, no URL paths, no exception
   * text. Every string here fits MAX_CHARS so summarize() never has to clip it.
   */
  const ERROR_TEXT = {
    signedOut: 'Signed out · sign in to aanya',
    offline: "Can't reach aanya · check internet",
    timeout: 'That took too long · try again',
    busy: 'aanya is busy · try again soon',
    transcribe: "Couldn't catch that · try again",
    speak: "Couldn't say the answer out loud",
    ask: 'Something went wrong · try again',
    model: 'AI model unavailable · try again later',
  };

  /** The HTTP status a voice error carries, from .status or its message. */
  function errorStatus(err) {
    if (!err) return null;
    const direct = Number(err.status || err.statusCode);
    if (Number.isFinite(direct) && direct >= 100 && direct < 600) return direct;
    // Only a status from aanya's own routes ("/ask 401: ...", "brain returned
    // 401"): a code inside a model provider's error text ("Error code: 403 -
    // {...credits...}") is the AI service's problem, not the person's sign-in.
    const m = String(err.message || err || '').match(/(?:\/[a-z][\w/-]*\s+|returned\s+)([1-5]\d\d)(?=[\s:)]|$)/i);
    return m ? Number(m[1]) : null;
  }

  function looksOffline(err) {
    const code = String((err && (err.code || (err.cause && err.cause.code))) || '');
    if (/^(ENOTFOUND|ECONNREFUSED|ECONNRESET|EHOSTUNREACH|ENETUNREACH|EAI_AGAIN|ETIMEDOUT|UND_ERR_CONNECT_TIMEOUT|UND_ERR_SOCKET)$/.test(code)) {
      return true;
    }
    const msg = String((err && err.message) || err || '').toLowerCase();
    return /fetch failed|network|getaddrinfo|socket hang up|econnre|enotfound|offline/.test(msg);
  }

  /**
   * Map any voice-step failure to one short, friendly line.
   * @param {'transcribe'|'ask'|'speak'} step
   * @param {*} err  an Error, a {status} object, a bare status number, or nothing
   */
  function friendlyError(step, err) {
    const e = typeof err === 'number' ? { status: err } : err;
    if (e && (e.code === 'AUTH')) return ERROR_TEXT.signedOut;
    if (e && (e.kind === 'provider'
      || /used all available credits|spending limit|insufficient.*(credit|balance)|aanya couldn.t get an answer/i.test(String(e.message || '')))) {
      return ERROR_TEXT.model;
    }
    const status = errorStatus(e);
    if (status === 401 || status === 403) return ERROR_TEXT.signedOut;
    if (status === 429) return ERROR_TEXT.busy;
    if (e && (e.name === 'AbortError' || e.code === 'ABORT_ERR' || e.name === 'TimeoutError')) {
      return ERROR_TEXT.timeout;
    }
    if (status === 408 || status === 504) return ERROR_TEXT.timeout;
    if (status == null && looksOffline(e)) return ERROR_TEXT.offline;
    if (step === 'transcribe') return ERROR_TEXT.transcribe;
    if (step === 'speak') return ERROR_TEXT.speak;
    return ERROR_TEXT.ask;
  }

  const api = {
    ERROR_TEXT,
    friendlyError,
    MAX_WORDS,
    MAX_CHARS,
    ELLIPSIS,
    LOW_VOLUME_THRESHOLD,
    WARNING_TEXT,
    toText,
    collapseWhitespace,
    stripMarkup,
    firstSentence,
    summarize,
    toVolume,
    toMuted,
    readVolume,
    combineVolume,
    volumeState,
    volumeWarning,
  };

  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  } else if (typeof window !== 'undefined') {
    window.NotchCopy = api;
  }
})();

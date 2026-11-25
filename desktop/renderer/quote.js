/* desktop/renderer/quote.js — quote a part of aanya's reply in your next message.
 *
 * Select text in one of her replies and a small "Quote" button appears by the
 * selection. Clicking it puts the selected words above the composer as a
 * quote (several can be added, each removable). When the message is sent the
 * quotes go first, as markdown block quotes ("> ..."), followed by what was
 * typed — a form the model already reads as "this is the part I mean" — and
 * the sent bubble shows them as a quote block rather than as raw "> " lines.
 *
 * app.js calls three things: AanyaQuote.wrap(text) when sending,
 * AanyaQuote.renderUser(bubble, text) when drawing a user bubble, and
 * AanyaQuote.clear() when the open conversation changes.
 *
 * The pure helpers (format / split) are exported for the node tests.
 */
(function () {
  'use strict';

  var MAX_QUOTE_CHARS = 1200;
  var MAX_QUOTES = 5;

  function tidy(text) {
    var t = String(text == null ? '' : text).replace(/\r\n?/g, '\n').replace(/ /g, ' ');
    t = t.split('\n').map(function (l) { return l.replace(/[ \t]+$/, ''); }).join('\n');
    t = t.replace(/\n{3,}/g, '\n\n').trim();
    if (t.length > MAX_QUOTE_CHARS) t = t.slice(0, MAX_QUOTE_CHARS).replace(/\s+\S*$/, '') + '…';
    return t;
  }

  /** quotes + what was typed → the text that is sent. */
  function format(quotes, text) {
    var blocks = (quotes || []).map(tidy).filter(Boolean).map(function (q) {
      return q.split('\n').map(function (l) { return l ? '> ' + l : '>'; }).join('\n');
    });
    var body = String(text == null ? '' : text).trim();
    if (!blocks.length) return body;
    return blocks.join('\n\n') + (body ? '\n\n' + body : '');
  }

  /** A sent message → { quotes: [...], text } (the reverse of format). Only
   *  block quotes at the very start count: a ">" later in a message is the
   *  person's own text. */
  function split(message) {
    var lines = String(message == null ? '' : message).replace(/\r\n?/g, '\n').split('\n');
    var quotes = [];
    var cur = null;
    var i = 0;
    for (; i < lines.length; i++) {
      var l = lines[i];
      if (/^>( |$)/.test(l)) {
        if (cur === null) cur = [];
        cur.push(l.replace(/^> ?/, ''));
      } else if (l.trim() === '' && cur !== null) {
        // a blank line ends one quote; another may follow
        quotes.push(cur.join('\n'));
        cur = null;
      } else if (l.trim() === '' && quotes.length) {
        continue;
      } else {
        break;
      }
    }
    if (cur !== null) quotes.push(cur.join('\n'));
    if (!quotes.length) return { quotes: [], text: String(message == null ? '' : message) };
    return { quotes: quotes, text: lines.slice(i).join('\n').replace(/^\n+/, '') };
  }

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = { format: format, split: split, tidy: tidy, MAX_QUOTE_CHARS: MAX_QUOTE_CHARS, MAX_QUOTES: MAX_QUOTES };
  }
  if (typeof document === 'undefined' || typeof window === 'undefined') return;
  if (window.AanyaQuote && window.AanyaQuote.__installed) return;

  var state = { quotes: [], pending: '' };
  var els = { btn: null, strip: null };

  // ── the strip above the composer ──────────────────────────────────────

  function strip() {
    if (els.strip && els.strip.isConnected) return els.strip;
    var wrap = document.querySelector('.composer-wrap');
    var composer = document.getElementById('composer');
    if (!wrap || !composer) return null;
    var s = document.createElement('div');
    s.className = 'quote-strip';
    s.id = 'composer-quote-strip';
    s.hidden = true;
    wrap.insertBefore(s, composer);
    s.addEventListener('click', function (e) {
      var b = e.target.closest ? e.target.closest('[data-quote-remove]') : null;
      if (!b) return;
      state.quotes.splice(Number(b.getAttribute('data-quote-remove')), 1);
      renderStrip();
      notify();
      focusComposer();
    });
    els.strip = s;
    return s;
  }

  function renderStrip() {
    var s = strip();
    if (!s) return;
    s.textContent = '';
    state.quotes.forEach(function (q, i) {
      var item = document.createElement('div');
      item.className = 'quote-chip';
      var text = document.createElement('div');
      text.className = 'quote-chip-text';
      text.textContent = q;
      var x = document.createElement('button');
      x.type = 'button';
      x.className = 'quote-chip-x';
      x.setAttribute('data-quote-remove', String(i));
      x.setAttribute('aria-label', 'Remove quote');
      x.title = 'Remove quote';
      x.textContent = '×';
      item.appendChild(text);
      item.appendChild(x);
      s.appendChild(item);
    });
    s.hidden = !state.quotes.length;
  }

  function focusComposer() {
    var input = document.getElementById('composer-input');
    if (input) { try { input.focus(); } catch (e) { /* ignore */ } }
  }

  // The send button is enabled by app.js from the input's own events.
  function notify() {
    var input = document.getElementById('composer-input');
    if (input) { try { input.dispatchEvent(new Event('input', { bubbles: true })); } catch (e) { /* ignore */ } }
  }

  function add(text) {
    var q = tidy(text);
    if (!q) return false;
    if (state.quotes.indexOf(q) >= 0) { focusComposer(); return true; }
    if (state.quotes.length >= MAX_QUOTES) state.quotes.shift();
    state.quotes.push(q);
    renderStrip();
    notify();
    focusComposer();
    return true;
  }

  // ── the floating button by a selection ────────────────────────────────

  function button() {
    if (els.btn) return els.btn;
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'quote-float';
    b.hidden = true;
    b.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">' +
      '<path d="M4 17h3.2l2-4V7H4v6h2.6L4 17zm9.8 0H17l2-4V7h-5.2v6h2.6l-2.6 4z"/></svg><span>Quote</span>';
    // Keep the selection: a normal mousedown on a button would clear it.
    b.addEventListener('mousedown', function (e) { e.preventDefault(); });
    b.addEventListener('click', function () {
      var text = state.pending;
      hideButton();
      try { window.getSelection().removeAllRanges(); } catch (e) { /* ignore */ }
      add(text);
    });
    document.body.appendChild(b);
    els.btn = b;
    return b;
  }

  function hideButton() {
    state.pending = '';
    if (els.btn) els.btn.hidden = true;
  }

  function answerOf(node) {
    var el = node && node.nodeType === 1 ? node : (node && node.parentElement);
    if (!el || !el.closest) return null;
    var a = el.closest('.msg-assistant .answer');
    if (!a || !a.closest('#messages-inner')) return null;
    if (a.querySelector('.answer-skeleton') || a.classList.contains('is-streaming')) return null;   // still being written
    return a;
  }

  function onSelection() {
    var sel = window.getSelection ? window.getSelection() : null;
    if (!sel || sel.isCollapsed || !sel.rangeCount) { hideButton(); return; }
    var a1 = answerOf(sel.anchorNode);
    var a2 = answerOf(sel.focusNode);
    // Both ends inside one of her replies (the same one): a selection that
    // runs across messages is a copy, not a quote.
    if (!a1 || a1 !== a2) { hideButton(); return; }
    var text = tidy(sel.toString());
    if (text.length < 2) { hideButton(); return; }
    var rect;
    try { rect = sel.getRangeAt(0).getBoundingClientRect(); } catch (e) { hideButton(); return; }
    if (!rect || (!rect.width && !rect.height)) { hideButton(); return; }
    state.pending = text;
    var b = button();
    b.hidden = false;
    var w = b.offsetWidth || 84;
    var h = b.offsetHeight || 30;
    var left = Math.min(Math.max(8, rect.left + rect.width / 2 - w / 2), window.innerWidth - w - 8);
    var top = rect.top - h - 8;
    if (top < 8) top = Math.min(window.innerHeight - h - 8, rect.bottom + 8);
    b.style.left = Math.round(left) + 'px';
    b.style.top = Math.round(top) + 'px';
  }

  var timer = null;
  function schedule() {
    if (timer) clearTimeout(timer);
    timer = setTimeout(onSelection, 120);
  }

  function wire() {
    document.addEventListener('selectionchange', schedule);
    document.addEventListener('mouseup', schedule);
    document.addEventListener('keyup', function (e) { if (e.shiftKey || e.key === 'Shift') schedule(); });
    document.addEventListener('mousedown', function (e) {
      if (els.btn && !els.btn.hidden && e.target !== els.btn && !els.btn.contains(e.target)) hideButton();
    });
    window.addEventListener('scroll', hideButton, true);
    window.addEventListener('resize', hideButton);
    window.addEventListener('blur', hideButton);
  }

  // ── what app.js calls ─────────────────────────────────────────────────

  /** The text to send: any quotes above the composer, then what was typed.
   *  The quotes are used up by the call. */
  function wrap(text) {
    if (!state.quotes.length) return text;
    var out = format(state.quotes, text);
    state.quotes = [];
    renderStrip();
    return out;
  }

  function clear() {
    if (!state.quotes.length) return;
    state.quotes = [];
    renderStrip();
    notify();
  }

  /** Draw a user bubble: leading quotes as a quote block, the rest as text. */
  function renderUser(bubble, text) {
    if (!bubble) return;
    var parts = split(text);
    bubble.textContent = '';
    if (!parts.quotes.length) { bubble.textContent = String(text == null ? '' : text); return; }
    parts.quotes.forEach(function (q) {
      var bq = document.createElement('blockquote');
      bq.className = 'user-quote';
      bq.textContent = q;
      bubble.appendChild(bq);
    });
    if (parts.text) {
      var body = document.createElement('div');
      body.className = 'user-quote-body';
      body.textContent = parts.text;
      bubble.appendChild(body);
    }
  }

  window.AanyaQuote = {
    __installed: true, wrap: wrap, clear: clear, renderUser: renderUser, add: add,
    has: function () { return state.quotes.length > 0; },
    format: format, split: split,
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wire);
  else wire();
})();

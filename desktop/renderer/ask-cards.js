/**
 * Question cards: aanya asking the person something mid-work (the brain's
 * ask_user tool, orchestrator/user_input.py). One card per question:
 *
 *   [tag]  Which account should I send it from?
 *          details (for an approval: exactly what will happen)
 *          ┌ Work       — sarah@company.com          ┐  ← options, recommended first
 *          └ Personal   — sarah@gmail.com            ┘
 *          [ Or type your own answer…        ] [Send]
 *
 * choice   tap an option (or tick several + Send when multi_select)
 * approval two buttons, the first is the go-ahead
 * text     just the box
 *
 * Once answered the card collapses to "You answered: …"; a question that
 * stopped mattering (you sent a new message instead, it timed out, the task
 * was stopped) collapses to a quiet line. Pure DOM, no app state: the caller
 * passes onAnswer / onDismiss and calls update() as events arrive.
 */
(function (root) {
  'use strict';

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  const CLOSED_TEXT = {
    superseded: 'You moved on, so this question was skipped.',
    expired: 'This question timed out.',
    cancelled: 'This question was cancelled.',
    dismissed: 'You skipped this question.',
  };

  /** What a resolved card says, from its status. Pure. */
  function resolvedLine(input) {
    if (!input) return '';
    if (input.status === 'answered' && input.secret) return 'Saved securely.';
    if (input.status === 'answered') return input.answer ? `You answered: ${input.answer}` : 'Answered.';
    return CLOSED_TEXT[input.status] || '';
  }

  /** The request body for an answer, validated against the card. Pure. */
  function answerBody(input, selected, text) {
    const labels = new Set((input.options || []).map((o) => o.label));
    const picked = (selected || []).filter((s) => labels.has(s));
    // A key keeps its line breaks; everything else is trimmed.
    const typed = input.secret ? String(text || '').replace(/^\s+|\s+$/g, '') : String(text || '').trim();
    if (!picked.length && !typed) return null;
    if (!input.multi_select && picked.length > 1) return null;
    return { selected: picked, text: typed };
  }

  function cardEl(input, { onAnswer, onDismiss } = {}) {
    const el = document.createElement('div');
    el.className = 'ask-card';
    el.dataset.inputId = input.id;
    el.setAttribute('role', 'group');
    el.setAttribute('aria-label', 'aanya needs your answer');
    let current = input;
    const chosen = new Set();

    function render() {
      const inp = current;
      el.classList.toggle('is-approval', inp.kind === 'approval');
      el.classList.toggle('is-app', !!(inp.app && inp.app.name));
      if (inp.status && inp.status !== 'pending') {
        el.classList.add('is-resolved');
        el.innerHTML = `<div class="ask-resolved">${esc(resolvedLine(inp))}</div>`;
        return;
      }
      el.classList.remove('is-resolved');
      const opts = inp.options || [];
      const tag = inp.header || (inp.kind === 'approval' ? 'Needs your OK' : 'Question');
      const app = inp.app && inp.app.name ? inp.app : null;
      const logo = app && /^[a-z0-9_-]+$/i.test(app.logo || '')
        ? `<img class="ask-logo" alt="" width="18" height="18" src="https://logos.composio.dev/api/${esc(app.logo)}">` : '';
      let html = `<div class="ask-top"><span class="ask-tag">${logo || '<span class="ask-dot" aria-hidden="true"></span>'}${esc(app ? app.name : tag)}</span>`
        + (onDismiss ? `<button type="button" class="ask-skip" title="Skip this question">Skip</button>` : '')
        + `</div><div class="ask-q">${esc(inp.question)}</div>`;
      if (inp.details) html += `<div class="ask-details">${esc(inp.details)}</div>`;
      if (inp.kind === 'approval') {
        html += '<div class="ask-approve">' + opts.map((o, i) =>
          `<button type="button" class="ask-btn${i === 0 ? ' primary' : ''}" data-label="${esc(o.label)}">${esc(o.label)}</button>`
        ).join('') + '</div>';
      } else if (opts.length) {
        html += `<div class="ask-opts${inp.multi_select ? ' multi' : ''}">` + opts.map((o, i) =>
          `<button type="button" class="ask-opt${chosen.has(o.label) ? ' on' : ''}" data-label="${esc(o.label)}" aria-pressed="${chosen.has(o.label)}">`
          + `<span class="ask-key">${inp.multi_select ? '<span class="ask-check"></span>' : i + 1}</span>`
          + `<span class="ask-opt-text"><span class="ask-label">${esc(o.label)}</span>`
          + (o.description ? `<span class="ask-desc">${esc(o.description)}</span>` : '')
          + '</span></button>'
        ).join('') + '</div>';
      }
      if (inp.secret) {
        // A password or key: hidden while typed, sent once, never shown again.
        const field = inp.secret.multiline
          ? '<textarea class="ask-input ask-secret" rows="4" maxlength="20000" spellcheck="false" autocomplete="off" placeholder="Paste the private key…" aria-label="Private key"></textarea>'
          : '<input class="ask-input ask-secret" type="password" maxlength="1000" autocomplete="off" placeholder="Type it here…" aria-label="Password">';
        html += `<form class="ask-own${inp.secret.multiline ? ' ask-own-tall' : ''}">${field}<button type="submit" class="ask-send">Save</button></form>`
          + '<div class="ask-secret-note">Saved encrypted. aanya uses it to connect and never sees or repeats it.</div>';
      } else if (inp.allow_other !== false || !opts.length) {
        const ph = opts.length ? 'Or type your own answer…' : 'Type your answer…';
        html += `<form class="ask-own"><input class="ask-input" type="text" maxlength="1000" placeholder="${ph}" aria-label="${ph}">`
          + `<button type="submit" class="ask-send">${inp.multi_select && opts.length ? 'Send' : 'Reply'}</button></form>`;
      } else if (inp.multi_select) {
        html += '<div class="ask-own"><button type="button" class="ask-send ask-send-only">Send</button></div>';
      }
      html += '<div class="ask-err" role="alert"></div>';
      el.innerHTML = html;
      wire();
    }

    async function submit(selected, text) {
      const body = answerBody(current, selected, text);
      if (!body) {
        showErr(current.multi_select ? 'Pick at least one option or type an answer.' : 'Pick an option or type an answer.');
        return;
      }
      el.classList.add('is-sending');
      el.querySelectorAll('button, input').forEach((b) => { b.disabled = true; });
      try {
        await onAnswer(current, body);
      } catch (err) {
        el.classList.remove('is-sending');
        el.querySelectorAll('button, input').forEach((b) => { b.disabled = false; });
        showErr((err && err.message) || 'That didn’t go through. Try again.');
      }
    }

    function showErr(msg) {
      const e = el.querySelector('.ask-err');
      if (e) e.textContent = msg || '';
    }

    function wire() {
      el.querySelectorAll('.ask-opt').forEach((b) => b.addEventListener('click', () => {
        const label = b.dataset.label;
        if (current.multi_select) {
          if (chosen.has(label)) chosen.delete(label); else chosen.add(label);
          b.classList.toggle('on', chosen.has(label));
          b.setAttribute('aria-pressed', String(chosen.has(label)));
          return;
        }
        submit([label], '');
      }));
      el.querySelectorAll('.ask-approve .ask-btn').forEach((b) => b.addEventListener('click', () => submit([b.dataset.label], '')));
      const form = el.querySelector('form.ask-own');
      if (form) form.addEventListener('submit', (e) => {
        e.preventDefault();
        const text = form.querySelector('.ask-input').value;
        submit(current.multi_select ? [...chosen] : [], text);
      });
      const only = el.querySelector('.ask-send-only');
      if (only) only.addEventListener('click', () => submit([...chosen], ''));
      const skip = el.querySelector('.ask-skip');
      if (skip) skip.addEventListener('click', () => onDismiss && onDismiss(current));
      // 1-9 picks an option while the card has focus (single choice only).
      el.addEventListener('keydown', (e) => {
        if (current.multi_select || current.kind === 'approval') return;
        if (e.target && e.target.classList && e.target.classList.contains('ask-input')) return;
        const n = Number(e.key);
        const o = (current.options || [])[n - 1];
        if (o) { e.preventDefault(); submit([o.label], ''); }
      });
    }

    el.update = (next) => {
      current = { ...current, ...next };
      render();
    };
    el.input = () => current;
    render();
    return el;
  }

  const api = { cardEl, resolvedLine, answerBody };
  root.AanyaAsk = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);

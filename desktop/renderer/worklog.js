/* aanya desktop — the work log under each reply.
 *
 * What a person sees while aanya works, instead of "30 steps":
 *
 *   ✓ Searched the web · amperity customer data platform
 *   ✓ Read 3 web pages · amperity.com, snowflake.com
 *     Nothing useful on their pricing page — checking the docs next.   ← her own words
 *   ✓ Handed this to 2 helpers
 *       ••• Compare pricing · Reading a web page · 34s
 *       ✓  Find the founders
 *   ••• Opening a web page · docs.amperity.com · 12s                    ← live line
 *
 * When everything is finished it folds into one line you can reopen:
 *   Searched the web, read 3 web pages · 1m 12s  ›
 *
 * Fed by app.js with the same events the old step list used (stream activity,
 * socket activity / task_log, task updates). It owns no network code, so a
 * reply restored after switching conversations keeps its element and keeps
 * updating; a reply drawn from saved history is rebuilt with fromHistory().
 */
(function (root) {
  'use strict';

  const P = () => root.AanyaPlain;
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const now = () => Date.now();

  function fmtElapsed(ms) {
    const s = Math.max(0, Math.round(ms / 1000));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m ${String(s % 60).padStart(2, '0')}s`;
    return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
  }

  const strip = (s) => String(s == null ? '' : s).replace(/\x1b\[[0-9;]*m/g, '');

  /** "note: …" anywhere in a progress line → the note's text, else ''. */
  function noteText(line) {
    const m = /(?:^|\s|[→↳┃])\s*(?:note|progress):\s*([\s\S]+)$/i.exec(strip(line));
    return m ? m[1].trim() : '';
  }

  // A helper's log line that is neither a tool step nor machinery, but a
  // sentence in its own words ("tests pass, pushing now") — worth showing.
  const MACHINERY = /^(→|↳|┃|✓|✗|◆|thinking\b|tool\b|using\b|tokens this run|delivered your thought|from the manager|\[|cleaned up|note:|progress:)/i;
  function sentenceNote(line) {
    const t = strip(line).replace(/^[\s→↳┃]+/, '').trim();
    if (t.length < 12 || t.length > 400 || !/\s/.test(t)) return '';
    if (MACHINERY.test(t) || /^(thinking|working on it)/i.test(t)) return '';
    if (!/[A-Za-z]{3}/.test(t)) return '';
    return t.length > 200 ? `${t.slice(0, 197)}…` : t;
  }

  // "using web search..." (a helper's own log) → web_search.
  function helperLogTool(message) {
    const m = /^\s*using\s+([a-z0-9 _.-]+?)\s*(?:\.\.\.|…)\s*$/i.exec(strip(message));
    return m ? m[1].trim().replace(/\s+/g, '_').toLowerCase() : '';
  }

  // Phrases that describe thinking, not a milestone worth keeping.
  const TRANSIENT = /^(thinking|working on it|getting ready|wrapping up|doing a few things)/i;

  /** Past tense for a present-tense phrase from AanyaPlain ("Searching the web…" → "Searched the web"). */
  function pastPhrase(present) {
    const s = String(present || '').replace(/…$/, '').trim();
    const rules = [
      [/^Searching/, 'Searched'], [/^Reading/, 'Read'], [/^Opening/, 'Opened'], [/^Checking/, 'Checked'],
      [/^Looking at/, 'Looked at'], [/^Looking up/, 'Looked up'], [/^Looking through/, 'Looked through'],
      [/^Working on your Mac/, 'Worked on your Mac'], [/^Working in/, 'Worked in'], [/^Working through/, 'Worked through'],
      [/^Writing/, 'Wrote'], [/^Filling in/, 'Filled in'], [/^Clicking through/, 'Clicked through'],
      [/^Getting/, 'Got'], [/^Making/, 'Made'], [/^Updating/, 'Updated'], [/^Connecting/, 'Connected'],
      [/^Learning/, 'Learned'], [/^Waiting/, 'Waited'], [/^Uploading/, 'Uploaded'], [/^Setting/, 'Set'],
      [/^Stopping/, 'Stopped'], [/^Using/, 'Used'], [/^Picking up/, 'Picked up'], [/^Sending/, 'Sent'],
      [/^Finding/, 'Found'], [/^Comparing/, 'Compared'], [/^Drafting/, 'Drafted'],
    ];
    for (const [re, to] of rules) if (re.test(s)) return s.replace(re, to);
    return s;
  }

  /** The short, readable detail for a tool call: the query, the site, the file. Never raw arguments. */
  function stepDetail(name, args) {
    const a = String(args || '');
    const pick = (key) => {
      const m = new RegExp(`(?:^|[,(\\s])${key}=([^,)]+)`, 'i').exec(a);
      return m ? m[1].trim().replace(/^['"]|['"]$/g, '') : '';
    };
    const n = String(name || '').toLowerCase();
    const host = (u) => { try { return new URL(/^https?:/i.test(u) ? u : `https://${u}`).hostname.replace(/^www\./, ''); } catch { return ''; } };
    if (n === 'web_search' || n === 'search_memory') return pick('query') || pick('q');
    if (/^(web_fetch|browser_navigate|web_api_call|web_api_probe)$/.test(n)) return host(pick('url'));
    if (n === 'read_file' || n === 'view_image' || n === 'send_file') {
      const p = pick('path') || pick('file_path');
      return p ? p.split('/').pop() : '';
    }
    return '';
  }

  // Merge a run of the same action: "Read a web page" ×3 → "Read 3 web pages".
  function countPhrase(past, count) {
    if (count <= 1) return past;
    const m = /^(\w+) an? (.+)$/.exec(past);
    if (m && !/\s(on|in|to|for)\s/.test(m[2])) {
      const noun = m[2].endsWith('s') ? m[2] : `${m[2].replace(/y$/, 'ie')}s`;
      return `${m[1]} ${count} ${noun}`;
    }
    return past;
  }

  const ICON = {
    done: '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    fail: '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M8 4.5v4.2M8 11.3v.2" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></svg>',
    stop: '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M4.5 8h7" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>',
    chev: '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M6 4l4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  };
  const DOTS = '<span class="wl-dots" aria-hidden="true"><i></i><i></i><i></i></span>';

  const TERMINAL = new Set(['done', 'failed', 'cancelled', 'canceled', 'interrupted', 'error']);

  class WorkLog {
    constructor({ startedAt = now(), live = true } = {}) {
      this.startedAt = startedAt;
      this.endedAt = null;
      this.live = live;
      this.streaming = live;
      this.items = [];          // { type:'step', past, details:[], count } | { type:'note', text } | { type:'helpers' }
      this.current = null;      // { phrase, detail, since, name }
      this.helpers = new Map(); // id -> { id, title, status, phrase, note, since, endedAt }
      this.open = false;        // the folded summary is opened
      this.el = document.createElement('div');
      this.el.className = 'worklog';
      this.el._worklog = this;
      if (this.el.addEventListener) this.el.addEventListener('click', (e) => {
        if (e.target.closest('.wl-summary')) { this.open = !this.open; this.render(); }
      });
      this.render();
    }

    /* ---- inputs ---------------------------------------------------- */

    /** One parsed progress step from app.js (kind/name/args/raw), or a raw line. */
    step(step, rawLine, taskId) {
      const raw = rawLine != null ? rawLine : (step && step.raw) || '';
      const note = noteText(raw);
      if (taskId) {
        // A helper's line: it updates that helper's row, never the main line.
        if (!this.helpers.has(String(taskId))) this.task({ task_id: taskId, status: 'running' });
        this.helperLog(taskId, raw, step);
        return;
      }
      if (note) { this.note(note); return; }
      if (!step) return;
      let phrase = '';
      let detail = '';
      let name = step.name || '';
      const lib = root.AanyaAppCards;
      if ((step.kind === 'app-use' || step.kind === 'app-connect') && step.app && lib) {
        phrase = step.kind === 'app-use' ? lib.usePhrase(step.app) : lib.connectPhrase(step.app);
        detail = step.app.account || '';
        name = `app:${step.app.slug || step.app.app}`;
      } else if (step.kind === 'tool' && step.name) {
        if (/^(start_task|resume_task|list_tasks|task_status|task_note|task_progress|get_tool_schema)$/.test(step.name)) {
          // Bookkeeping: shown as helper rows (start_task) or not at all.
          return;
        }
        phrase = P().toolPhrase(step.name);
        detail = stepDetail(step.name, step.args);
      } else {
        phrase = P().stepPhrase(raw);
        if (!phrase) return;
      }
      this.setLive(phrase, detail, name);
    }

    setLive(phrase, detail, name) {
      phrase = String(phrase || '').replace(/…$/, '');
      if (this.current && this.current.phrase === phrase && this.current.name === name) {
        if (detail && !this.current.details.includes(detail)) this.current.details.push(detail);
        this.current.count += 1;
        this.current.detail = detail || this.current.detail;
      } else {
        this.commitCurrent();
        this.current = { phrase, detail, details: detail ? [detail] : [], count: 1, since: now(), name };
      }
      this.render();
    }

    commitCurrent() {
      const c = this.current;
      this.current = null;
      if (!c || TRANSIENT.test(c.phrase)) return;
      const past = pastPhrase(c.phrase);
      const last = this.items[this.items.length - 1];
      if (last && last.type === 'step' && last.base === past) {
        last.count += c.count;
        for (const d of c.details) if (!last.details.includes(d)) last.details.push(d);
        return;
      }
      this.items.push({ type: 'step', base: past, count: c.count, details: c.details.slice() });
    }

    note(text) {
      const t = String(text || '').replace(/\s+/g, ' ').trim();
      if (!t) return;
      const last = this.items[this.items.length - 1];
      if (last && last.type === 'note' && last.text === t) return;
      this.commitCurrent();
      this.items.push({ type: 'note', text: t.length > 320 ? `${t.slice(0, 317)}…` : t });
      this.render();
    }

    /** A background helper's status update (title / status / current_step). */
    task(t) {
      if (!t) return;
      const id = String(t.task_id || t.id || '');
      if (!id) return;
      let h = this.helpers.get(id);
      if (!h) {
        h = { id, title: t.title || 'A helper', status: t.status || 'running', phrase: '', note: '', since: now(), endedAt: null };
        this.helpers.set(id, h);
        if (!this.items.some((i) => i.type === 'helpers')) {
          this.commitCurrent();
          this.items.push({ type: 'helpers' });
        }
      }
      if (t.title) h.title = t.title;
      if (t.status) h.status = String(t.status).toLowerCase();
      if (typeof t.elapsed_seconds === 'number' && !h.endedAt) h.since = now() - t.elapsed_seconds * 1000;
      if (t.current_step) {
        const p = P().stepPhrase(t.current_step) || (helperLogTool(t.current_step) ? P().toolPhrase(helperLogTool(t.current_step)) : '');
        if (p) h.phrase = p.replace(/…$/, '');
      }
      if (TERMINAL.has(h.status) && !h.endedAt) h.endedAt = now();
      this.render();
      this.maybeFinish();
    }

    /** One line from a helper's own log ("using web search...", "note: …"). */
    helperLog(taskId, message, step) {
      const h = this.helpers.get(String(taskId));
      if (!h) return;
      const note = noteText(message);
      if (note) { h.note = note.length > 200 ? `${note.slice(0, 197)}…` : note; this.render(); return; }
      const raw = strip(message);
      // A refused or failed call did not do what its phrase says: drop it so
      // "Running a command" never stays up over work that went elsewhere.
      if (/✗\s*tool\b|\bfailed\s+—|\brefused:/i.test(raw)) { h.phrase = ''; this.render(); return; }
      // A coding agent's own step line means the agent is the one working now.
      if (/↳\s*(?:cursor|claude)/i.test(raw)) { h.phrase = 'Writing code'; this.render(); return; }
      let phrase = '';
      const tool = helperLogTool(message);
      if (tool) phrase = P().toolPhrase(tool);
      else if (step && step.kind === 'tool' && step.name) phrase = P().toolPhrase(step.name);
      else phrase = P().stepPhrase(message);
      if (phrase && !TRANSIENT.test(phrase)) { h.phrase = phrase.replace(/…$/, ''); this.render(); return; }
      const said = !phrase && !tool && !(step && step.kind === 'tool') ? sentenceNote(message) : '';
      if (said) { h.note = said; this.render(); }
    }

    /** The reply itself has arrived (helpers may still be going). */
    answered() {
      this.streaming = false;
      this.commitCurrent();
      this.render();
      this.maybeFinish();
    }

    maybeFinish() {
      if (this.streaming) return;
      for (const h of this.helpers.values()) if (!TERMINAL.has(h.status)) return;
      this.finish();
    }

    finish() {
      if (!this.live) return;
      this.live = false;
      this.streaming = false;
      this.commitCurrent();
      this.endedAt = now();
      this.render();
    }

    /** Rebuild from a saved reply: its activity lines and its tasks. */
    static fromHistory(activity, tasks, parse) {
      const wl = new WorkLog({ live: false });
      wl.live = true; // collect, then fold
      wl.streaming = true;
      let first = null;
      let last = null;
      for (const item of activity || []) {
        const text = typeof item === 'string' ? item : (item && (item.text || item.message)) || '';
        const tid = item && typeof item === 'object' ? item.task_id : null;
        const ts = item && typeof item === 'object' && item.ts ? Number(item.ts) * (item.ts < 1e12 ? 1000 : 1) : null;
        if (ts) { first = first || ts; last = ts; }
        if (tid && !wl.helpers.has(String(tid))) continue; // helper lines only once their row exists
        wl.step(parse ? parse(text, tid) : null, text, tid);
      }
      for (const t of tasks || []) wl.task(t);
      wl.commitCurrent();
      wl.streaming = false;
      // A helper still at work (you came back mid-task): stay open and live.
      wl.live = [...wl.helpers.values()].some((h) => !TERMINAL.has(h.status));
      if (first && last && last > first) { wl.startedAt = first; wl.endedAt = last; } else { wl.startedAt = null; wl.endedAt = null; }
      wl.render();
      return wl;
    }

    /* ---- output ---------------------------------------------------- */

    hasContent() {
      return this.items.length > 0 || this.helpers.size > 0;
    }

    summary() {
      // The same action across the whole log adds up ("read 3 web pages"),
      // in the order each first happened.
      const totals = new Map();
      for (const i of this.items) {
        if (i.type === 'step') totals.set(i.base, (totals.get(i.base) || 0) + i.count);
        if (i.type === 'helpers') totals.set(this.helperLine().replace(/^(\d+ helpers|A helper) did this$/, (m, who) => (who === 'A helper' ? 'handed this to a helper' : `handed this to ${who}`)), 0);
      }
      const phrases = [...totals].map(([base, n]) => (n ? countPhrase(base, n) : base));
      const shown = phrases.slice(0, 3);
      let text = shown.map((p, k) => (k ? p.charAt(0).toLowerCase() + p.slice(1) : p)).join(', ');
      if (phrases.length > 3) text += ` and ${phrases.length - 3} more`;
      const took = this.startedAt && this.endedAt ? fmtElapsed(this.endedAt - this.startedAt) : '';
      return { text: text || 'Worked on it', took };
    }

    helpersRunning() {
      return [...this.helpers.values()].some((h) => !TERMINAL.has(h.status));
    }

    helperLine() {
      const n = this.helpers.size;
      if (this.helpersRunning()) return n === 1 ? 'A helper is working on this' : `${n} helpers are working on this`;
      return n === 1 ? 'A helper did this' : `${n} helpers did this`;
    }

    renderItem(i) {
      if (i.type === 'note') return `<div class="wl-note">${esc(i.text)}</div>`;
      if (i.type === 'helpers') {
        const rows = [...this.helpers.values()].map((h) => this.renderHelper(h)).join('');
        const running = this.helpersRunning();
        const ico = running ? DOTS : `<span class="wl-ico">${ICON.done}</span>`;
        return `<div class="wl-row${running ? ' is-live' : ' is-done'}">${ico}<span class="wl-text">${esc(this.helperLine())}</span></div>`
          + `<div class="wl-helpers">${rows}</div>`;
      }
      const shown = i.details.slice(0, 2);
      const more = i.details.length > 2 ? ` +${i.details.length - 2}` : '';
      const detail = shown.length ? `<span class="wl-detail">${esc(shown.join(', '))}${more}</span>` : '';
      return `<div class="wl-row is-done"><span class="wl-ico">${ICON.done}</span><span class="wl-text">${esc(countPhrase(i.base, i.count))}</span>${detail}</div>`;
    }

    renderHelper(h) {
      const st = h.status;
      const running = !TERMINAL.has(st);
      const word = st === 'done' ? '' : st === 'failed' || st === 'error' ? 'Didn’t finish'
        : st === 'cancelled' || st === 'canceled' ? 'Stopped' : st === 'interrupted' ? 'Interrupted'
          : st === 'queued' ? 'Waiting to start' : (h.phrase || 'Working on it');
      const ico = running ? DOTS
        : st === 'done' ? `<span class="wl-ico">${ICON.done}</span>`
          : st === 'failed' || st === 'error' || st === 'interrupted' ? `<span class="wl-ico is-fail">${ICON.fail}</span>`
            : `<span class="wl-ico">${ICON.stop}</span>`;
      const time = running ? `<span class="wl-time" data-since="${h.since}">${fmtElapsed(now() - h.since)}</span>` : '';
      const note = h.note && running ? `<div class="wl-hnote">${esc(h.note)}</div>` : '';
      return `<div class="wl-helper${running ? ' is-live' : ''}" data-task-id="${esc(h.id)}">`
        + `<div class="wl-hline">${ico}<span class="wl-htitle">${esc(h.title)}</span>`
        + (word ? `<span class="wl-hstate">${esc(word)}</span>` : '') + time + '</div>' + note + '</div>';
    }

    render() {
      const el = this.el;
      const active = this.live;
      el.classList.toggle('live', active);
      el.classList.toggle('is-folded', !active && !this.open);
      if (!active && !this.hasContent()) { el.hidden = true; el.innerHTML = ''; return; }
      el.hidden = false;
      const list = this.items.map((i) => this.renderItem(i)).join('');
      let liveLine = '';
      if (active && this.streaming) {
        const c = this.current;
        const phrase = c ? c.phrase : 'Thinking';
        const detail = c && c.detail ? `<span class="wl-detail">${esc(c.detail)}</span>` : '';
        const since = c ? c.since : this.startedAt;
        liveLine = `<div class="wl-live" role="status">${DOTS}<span class="wl-now">${esc(phrase)}</span>${detail}`
          + `<span class="wl-time" data-since="${since}">${fmtElapsed(now() - since)}</span></div>`;
      }
      let html;
      if (active) {
        html = `<div class="wl-list">${list}</div>${liveLine}`;
      } else {
        const s = this.summary();
        html = `<button type="button" class="wl-summary" aria-expanded="${this.open}">`
          + `<span class="wl-stext">${esc(s.text)}</span>${s.took ? `<span class="wl-took">${esc(s.took)}</span>` : ''}`
          + `<span class="wl-chev">${ICON.chev}</span></button>`
          + `<div class="wl-list">${list}</div>`;
      }
      // Rebuilding every row on each step replayed their fade-in: patch instead.
      if (html !== this._html) {
        this._html = html;
        const M = (typeof window !== 'undefined' && window.AanyaMorph) || null;
        if (M) M.morph(el, html); else el.innerHTML = html;
      }
      tickOne(el);
    }
  }

  function tickOne(scope) {
    const t = now();
    for (const span of scope.querySelectorAll('.wl-time[data-since]')) {
      const since = Number(span.dataset.since);
      if (since) span.textContent = fmtElapsed(t - since);
    }
  }

  // One clock for every live log on screen.
  if (typeof document !== 'undefined' && !root.__aanyaWorklogClock) {
    root.__aanyaWorklogClock = setInterval(() => {
      for (const el of document.querySelectorAll('.worklog.live')) tickOne(el);
    }, 1000);
  }

  const api = { WorkLog, pastPhrase, stepDetail, countPhrase, noteText, helperLogTool, fmtElapsed };
  root.AanyaWorkLog = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);

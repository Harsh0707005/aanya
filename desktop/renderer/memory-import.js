/* memory-import.js: bring memory over from another assistant.
 *
 * Self-contained like memory.js: it owns its own dialog, requests and
 * polling, and talks to the server only through window.aanya.apiRequest (plus
 * two bridge calls for picking and sending a large file). memory.js mounts it
 * and gives it a place for the progress strip.
 *
 *   window.AanyaMemoryImport = { mount(opts), open(view), close(), refresh() }
 *   opts: { strip: element, onDone: fn }   strip = where progress shows in Memory
 *
 * A job keeps running on the server whether or not the dialog, the Memory
 * screen or the app is open; the poller here only reports it. It runs while
 * something is in progress and stops when nothing is.
 */
(function () {
  'use strict';
  if (window.AanyaMemoryImport && window.AanyaMemoryImport.__installed) return;

  var LOGO = {
    chatgpt: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z"/></svg>',
    claude: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="#D97757" d="m4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z"/></svg>',
    other: '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">' +
      '<path d="M5 5h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-6.5L8 20.5V17H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2z"/>' +
      '<path d="M8 11h.01M12 11h.01M16 11h.01" stroke-width="2.2"/></svg>',
  };
  var SOURCES = {
    chatgpt: {
      name: 'ChatGPT', line: 'Your chats, custom instructions and what it was told about you.',
      open: 'https://chatgpt.com/#settings/DataControls', home: 'https://chatgpt.com',
      steps: [
        'Open ChatGPT and go to <b>Settings</b>, then <b>Data controls</b>, then <b>Export data</b>, and confirm.',
        'ChatGPT emails you a download link, usually within a few minutes. Download the zip file.',
        'Drop that zip here, exactly as it came. No need to open it.',
      ],
    },
    claude: {
      name: 'Claude', line: 'Your chats, projects and saved memories.',
      open: 'https://claude.ai/settings/data-privacy-controls', home: 'https://claude.ai',
      steps: [
        'Open Claude and go to <b>Settings</b>, then <b>Privacy</b>, then <b>Export data</b>.',
        'Claude emails you a download link, usually within a few minutes. Download the zip file.',
        'Drop that zip here, exactly as it came. No need to open it.',
      ],
    },
    other: { name: 'Another assistant', line: 'Gemini, Copilot, Perplexity, or anything else. One prompt gets it all.' },
  };

  var state = { opts: {}, view: 'home', open: false, imports: [], loaded: false, timer: null, seen: {}, replaceId: null,
    sending: false, error: '', prompt: '', draft: '', label: '', tick: 0, confirm: null };
  var els = {};

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function api(method, path, body) {
    if (!window.aanya || typeof window.aanya.apiRequest !== 'function') return Promise.reject(new Error('aanya bridge unavailable'));
    return window.aanya.apiRequest({ method: method, path: path, body: body }).then(function (r) { return r && r.data; });
  }
  function plain(err, fallback) {
    var m = err && (err.message || (err.data && err.data.detail));
    // Server sentences written for people pass through; anything that looks like a raw error does not.
    if (typeof m === 'string' && m.length < 180 && !/[{}<>]|Error:|\b\d{3}\b/.test(m)) return m;
    return fallback;
  }
  function isActive(i) { return i.status === 'processing' || i.status === 'waiting'; }
  function needsYou(i) { return i.status === 'needs_you'; }
  // What the person can do when she is stuck: let her try again, open her
  // browser to sign in, or just upload the file themselves.
  function needsYouActions(i, small) {
    var cls = 'mm-btn' + (small ? ' mm-btn-small' : ' mm-btn-small');
    var home = (SOURCES[i.source] || {}).home;
    return (i.can_fetch_again ? '<button type="button" class="' + cls + ' mm-btn-go" data-mi="fetch-again" data-id="' + i.id + '">Try again</button>' : '') +
      (home ? '<button type="button" class="' + cls + '" data-mi="her-browser" data-url="' + esc(home) + '">Open aanya’s browser</button>' : '') +
      '<button type="button" class="' + cls + '" data-mi="upload-instead" data-id="' + i.id + '" data-source="' + esc(i.source) + '">Upload it myself</button>';
  }
  function size(n) {
    if (!(n > 0)) return '';
    return n > 1048576 ? (n / 1048576).toFixed(n > 104857600 ? 0 : 1) + ' MB' : Math.max(1, Math.round(n / 1024)) + ' KB';
  }

  // ── what one import looks like in words ──────────────────────────────
  function statusLine(i) {
    if (i.status === 'waiting') return 'aanya is asking ' + i.name + ' for your export in her browser. If she needs you, she will say so here.';
    if (i.status === 'needs_you') return i.message || 'aanya needs you to finish this.';
    if (i.status === 'processing') {
      if (i.stage === 'queued' || i.stage === 'reading' || !i.parts_total) return 'Reading your ' + (i.kind === 'text' ? 'notes' : 'export') + '…';
      return i.saved + (i.saved === 1 ? ' thing' : ' things') + ' learned so far' +
        (i.conversations ? ' from ' + i.conversations + (i.conversations === 1 ? ' conversation' : ' conversations') : '');
    }
    if (i.status === 'done') {
      var s = i.saved === 0 ? 'Nothing new to learn: aanya already knew it, or there was nothing lasting in it.'
        : i.saved + (i.saved === 1 ? ' thing' : ' things') + ' added to Memory';
      if (i.skipped > 0) s += '. The ' + i.skipped + ' oldest conversations were left out';
      return s;
    }
    return i.error || 'That didn’t work. Try again.';
  }
  function pct(i) {
    if (i.status !== 'processing' || !i.parts_total) return 0;
    return Math.max(4, Math.min(100, Math.round((i.parts_done / i.parts_total) * 100)));
  }
  function progressBar(i) {
    var p = pct(i);
    return '<div class="mi-bar' + (p ? '' : ' is-unknown') + '" role="progressbar" aria-label="Progress"' +
      (p ? ' aria-valuenow="' + p + '" aria-valuemin="0" aria-valuemax="100"' : '') + '><span style="width:' + (p || 35) + '%"></span></div>';
  }
  function justLearned(i) {
    var r = i.recent || [];
    if (i.status !== 'processing' || !r.length) return '';
    return '<div class="mi-just"><span class="mi-just-k">Just learned</span><span class="mi-just-t">' + esc(r[state.tick % r.length]) + '</span></div>';
  }

  // ── the strip in the Memory screen ───────────────────────────────────
  function renderStrip() {
    var host = state.opts.strip;
    if (!host) return;
    var live = state.imports.filter(function (i) { return isActive(i) || needsYou(i); });
    if (!live.length) { host.innerHTML = ''; host.hidden = true; return; }
    host.hidden = false;
    host.innerHTML = live.map(function (i) {
      if (needsYou(i)) {
        return '<div class="mi-strip mi-strip-ask">' +
          '<span class="mi-logo mi-logo-s">' + (LOGO[i.source] || LOGO.other) + '</span>' +
          '<div class="mi-strip-main"><div class="mi-strip-top"><b>aanya needs you to bring your ' + esc(i.name) + ' memory over</b></div>' +
          '<div class="mi-ask-text">' + esc(statusLine(i)) + '</div>' +
          '<div class="mi-btnrow">' + needsYouActions(i, true) + '</div></div></div>';
      }
      return '<div class="mi-strip" data-mi="open">' +
        '<span class="mi-logo mi-logo-s">' + (LOGO[i.source] || LOGO.other) + '</span>' +
        '<div class="mi-strip-main"><div class="mi-strip-top"><b>' + (i.status === 'waiting' ? 'Getting your ' + esc(i.name) + ' export' : 'Learning from ' + esc(i.name)) +
        '</b><span class="mi-dots" aria-hidden="true"><i></i><i></i><i></i></span><span class="mi-strip-count">' + esc(i.status === 'waiting' ? '' : statusLine(i)) + '</span></div>' +
        progressBar(i) + justLearned(i) + '</div>' +
        '<button type="button" class="mm-btn mm-btn-small" data-mi="open">Details</button></div>';
    }).join('');
  }

  // ── the dialog ───────────────────────────────────────────────────────
  function build() {
    if (els.root) return;
    var root = document.createElement('div');
    root.id = 'aanya-mem-import';
    root.className = 'mi-overlay';
    root.hidden = true;
    root.innerHTML = '<div class="mi-dialog" role="dialog" aria-modal="true" aria-labelledby="mi-title"><div class="mi-view" id="mi-view"></div></div>';
    document.body.appendChild(root);
    els.root = root;
    els.view = root.querySelector('#mi-view');
    root.addEventListener('mousedown', function (e) { if (e.target === root) close(); });
    root.addEventListener('click', onClick);
    root.addEventListener('input', function (e) {
      if (e.target.id === 'mi-paste') { state.draft = e.target.value; syncGo(); }
      if (e.target.id === 'mi-label') state.label = e.target.value;
    });
    document.addEventListener('keydown', function (e) {
      if (!state.open || e.key !== 'Escape') return;
      e.preventDefault(); e.stopPropagation();
      if (state.view === 'home') close(); else show('home');
    }, true);
    ['dragenter', 'dragover'].forEach(function (ev) {
      root.addEventListener(ev, function (e) { var z = zone(e); if (z) { e.preventDefault(); z.classList.add('is-over'); } });
    });
    root.addEventListener('dragleave', function (e) { var z = zone(e); if (z) z.classList.remove('is-over'); });
    root.addEventListener('drop', function (e) {
      var z = zone(e); if (!z) return;
      e.preventDefault(); z.classList.remove('is-over');
      var f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      var p = f && window.aanya && window.aanya.getPathForFile ? window.aanya.getPathForFile(f) : null;
      if (p) send(p, f.name); else { state.error = 'Couldn’t read that file. Use “Choose file” instead.'; render(); }
    });
  }
  function zone(e) { return e.target && e.target.closest ? e.target.closest('.mi-drop') : null; }
  function syncGo() { var b = els.view.querySelector('[data-mi="learn-text"]'); if (b) b.disabled = state.sending || state.draft.trim().length < 40; }

  function head(title, sub, back) {
    return '<header class="mi-head">' +
      (back ? '<button type="button" class="mi-back" data-mi="home" aria-label="Back">‹ Back</button>' : '') +
      '<button type="button" class="mm-iconbtn mi-x" data-mi="close" aria-label="Close" title="Close (Esc)">×</button>' +
      '<h2 class="mi-title" id="mi-title">' + title + '</h2>' + (sub ? '<p class="mi-sub">' + sub + '</p>' : '') + '</header>';
  }

  function importRow(i) {
    var actions = '';
    if (state.confirm === i.id) {
      actions = '<span class="mi-ask">Delete the ' + (i.saved || 0) + ' things it added too?</span>' +
        '<button type="button" class="mm-btn mm-btn-small mm-btn-danger" data-mi="forget" data-id="' + i.id + '">Delete them</button>' +
        '<button type="button" class="mm-btn mm-btn-small" data-mi="remove" data-id="' + i.id + '">Keep them</button>' +
        '<button type="button" class="mm-linkbtn" data-mi="cancel-confirm">Cancel</button>';
    } else {
      if (i.status === 'failed' && i.can_retry) actions += '<button type="button" class="mm-btn mm-btn-small" data-mi="retry" data-id="' + i.id + '">Try again</button>';
      if (i.status === 'done' && i.saved > 0) actions += '<button type="button" class="mm-linkbtn" data-mi="see">See them</button>';
      actions += '<button type="button" class="mm-linkbtn" data-mi="' + (i.status === 'done' && i.saved > 0 ? 'ask-remove' : 'remove') + '" data-id="' + i.id + '">' +
        (isActive(i) ? 'Stop' : 'Remove') + '</button>';
    }
    if (needsYou(i)) {
      return '<li class="mi-row is-needs_you">' +
        '<span class="mi-logo mi-logo-s">' + (LOGO[i.source] || LOGO.other) + '</span>' +
        '<div class="mi-row-main"><div class="mi-row-name">' + esc(i.name) + '<span class="mi-pill">Needs you</span></div>' +
        '<div class="mi-row-status">' + esc(statusLine(i)) + '</div>' +
        '<div class="mi-btnrow">' + needsYouActions(i) + '</div></div>' +
        '<div class="mi-row-actions"><button type="button" class="mm-linkbtn" data-mi="remove" data-id="' + i.id + '">Remove</button></div></li>';
    }
    return '<li class="mi-row is-' + esc(i.status) + '">' +
      '<span class="mi-logo mi-logo-s">' + (LOGO[i.source] || LOGO.other) + '</span>' +
      '<div class="mi-row-main"><div class="mi-row-name">' + esc(i.name) +
        (isActive(i) ? '<span class="mi-dots" aria-hidden="true"><i></i><i></i><i></i></span>' : '') + '</div>' +
        '<div class="mi-row-status">' + esc(statusLine(i)) + '</div>' +
        (isActive(i) ? progressBar(i) + justLearned(i) : '') +
      '</div><div class="mi-row-actions">' + actions + '</div></li>';
  }

  function viewHome() {
    var cards = ['chatgpt', 'claude', 'other'].map(function (k) {
      var s = SOURCES[k];
      return '<button type="button" class="mi-card" data-mi="view" data-view="' + k + '">' +
        '<span class="mi-logo">' + LOGO[k] + '</span><span class="mi-card-name">' + esc(s.name) + '</span>' +
        '<span class="mi-card-line">' + esc(s.line) + '</span></button>';
    }).join('');
    var list = state.imports.length
      ? '<h3 class="mi-h3">' + (state.imports.some(needsYou) ? 'Waiting on you' : state.imports.some(isActive) ? 'In progress and earlier' : 'Earlier') + '</h3><ul class="mi-rows">' + state.imports.map(importRow).join('') + '</ul>'
      : '';
    return head('Bring your memory over', 'Used another assistant before? aanya can read what it knows about you and start from there, instead of from zero.') +
      '<div class="mi-cards">' + cards + '</div>' +
      (state.error ? '<p class="mm-err">' + esc(state.error) + '</p>' : '') + list +
      '<p class="mi-note">It keeps going if you close this. What she learns shows in Memory, marked with where it came from, and you can edit or delete any of it.</p>';
  }

  function viewSource(k) {
    var s = SOURCES[k];
    var waiting = state.imports.some(function (i) { return i.source === k && i.status === 'waiting'; });
    var steps = s.steps.map(function (t, n) {
      return '<li>' + t + (n === 0 ? ' <button type="button" class="mm-linkbtn" data-mi="ext" data-url="' + esc(s.open) + '">Open the export page</button>' : '') + '</li>';
    }).join('');
    return head('<span class="mi-logo mi-logo-s">' + LOGO[k] + '</span>From ' + esc(s.name), '', true) +
      '<ol class="mi-steps">' + steps + '</ol>' +
      '<div class="mi-drop' + (state.sending ? ' is-sending' : '') + '">' +
        (state.sending ? '<b>Sending ' + esc(state.sending) + '…</b><span>Large exports take a minute. You can close this.</span>'
          : '<b>Drop the zip here</b><span>or</span><button type="button" class="mm-btn mm-btn-go" data-mi="pick">Choose file</button>') +
      '</div>' +
      (state.error ? '<p class="mm-err">' + esc(state.error) + '</p>' : '') +
      '<div class="mi-or"><span>or</span></div>' +
      '<section class="mi-alt">' +
        '<div class="mi-alt-text"><h3 class="mi-alt-title">Let aanya get it</h3>' +
        '<p class="mi-p">She opens ' + esc(s.name) + ' in her own browser, asks for the export, and brings it in when the link arrives. Sign in to ' + esc(s.name) + ' in her browser first. If she can’t reach the email with the link, she will tell you.</p></div>' +
        '<div class="mi-alt-actions"><button type="button" class="mm-btn mm-btn-go" data-mi="fetch"' + (waiting ? ' disabled' : '') + '>' + (waiting ? 'She’s on it' : 'Ask aanya to get it') + '</button>' +
        '<button type="button" class="mm-btn" data-mi="her-browser" data-url="' + esc(s.home) + '">Open aanya’s browser</button></div>' +
      '</section>' +
      '<p class="mi-note">aanya reads what you wrote, your saved instructions and memories, and keeps what will still matter later. The export file is deleted from aanya once she has finished.</p>';
  }

  function viewOther() {
    return head('<span class="mi-logo mi-logo-s">' + LOGO.other + '</span>From another assistant', 'Works with Gemini, Copilot, Perplexity, or anything that knows you.', true) +
      '<ol class="mi-steps mi-steps-wide">' +
        '<li><div class="mi-step-top"><span>Copy this prompt and paste it into the other assistant.</span>' +
          '<button type="button" class="mm-btn mm-btn-small mm-btn-go" data-mi="copy">Copy prompt</button></div>' +
          '<pre class="mi-prompt" tabindex="0">' + esc(state.prompt || 'Loading…') + '</pre></li>' +
        '<li><span>Copy its whole answer and paste it below.</span>' +
          '<textarea id="mi-paste" class="mi-paste" rows="7" placeholder="Paste the answer here" aria-label="The other assistant’s answer">' + esc(state.draft) + '</textarea>' +
          '<div class="mi-btnrow"><input id="mi-label" class="mm-input mi-label" type="text" maxlength="40" placeholder="Which assistant? (optional)" value="' + esc(state.label) + '" aria-label="Which assistant">' +
          '<button type="button" class="mm-btn mm-btn-go" data-mi="learn-text"' + (state.sending || state.draft.trim().length < 40 ? ' disabled' : '') + '>' + (state.sending ? 'Sending…' : 'Learn from this') + '</button>' +
          '<button type="button" class="mm-linkbtn" data-mi="pick">or choose a file</button></div></li>' +
      '</ol>' + (state.error ? '<p class="mm-err">' + esc(state.error) + '</p>' : '') +
      '<p class="mi-note">Long answer? Ask it to continue, then paste everything together.</p>';
  }

  function render() {
    if (!els.view || !state.open) return;
    var keep = document.activeElement && document.activeElement.id;
    var pos = keep === 'mi-paste' ? document.activeElement.selectionStart : null;
    var scroll = els.view.querySelector('.mi-prompt'); var top = scroll ? scroll.scrollTop : 0;
    els.view.innerHTML = state.view === 'home' ? viewHome() : state.view === 'other' ? viewOther() : viewSource(state.view);
    if (keep) { var el = document.getElementById(keep); if (el) { el.focus(); if (pos != null) { try { el.setSelectionRange(pos, pos); } catch (e) { /* ignore */ } } } }
    scroll = els.view.querySelector('.mi-prompt'); if (scroll) scroll.scrollTop = top;
  }

  function show(view) {
    state.view = SOURCES[view] ? view : 'home';
    state.error = ''; state.confirm = null;
    if (state.view === 'home') state.replaceId = null;
    if (state.view === 'other' && !state.prompt) {
      api('GET', '/memory/imports/prompt').then(function (d) { state.prompt = (d && d.prompt) || ''; if (state.view === 'other') render(); }).catch(function () {});
    }
    render();
  }

  // ── actions ──────────────────────────────────────────────────────────
  function send(path, name) {
    if (state.sending) return;
    var source = state.view === 'home' ? 'other' : state.view;
    state.sending = name || 'your file'; state.error = ''; render();
    window.aanya.memoryImportUpload({ path: path, source: source, label: source === 'other' ? state.label.trim() : '' })
      .then(function () {
        state.sending = false; state.draft = ''; state.view = 'home';
        var old = state.replaceId; state.replaceId = null;
        if (old) { delete state.seen[old]; return api('DELETE', '/memory/imports/' + old).catch(function () {}).then(refresh); }
        return refresh();
      })
      .catch(function (err) { state.sending = false; state.error = plain(err, 'Couldn’t send that file. Please try again.'); render(); });
  }

  function onClick(e) {
    var t = e.target && e.target.closest ? e.target.closest('[data-mi]') : null;
    if (!t) return;
    var act = t.getAttribute('data-mi'), id = Number(t.getAttribute('data-id'));
    var fail = function (msg) { return function (err) { state.error = plain(err, msg); render(); }; };
    if (act === 'close') close();
    else if (act === 'home') show('home');
    else if (act === 'view') show(t.getAttribute('data-view'));
    else if (act === 'ext') { if (window.aanya.openExternal) window.aanya.openExternal(t.getAttribute('data-url')); }
    else if (act === 'her-browser') { if (window.aanya.openAanyaBrowser) window.aanya.openAanyaBrowser(t.getAttribute('data-url')); }
    else if (act === 'pick') {
      window.aanya.memoryImportPick().then(function (r) { if (r && !r.canceled) send(r.path, r.name + (r.size ? ' (' + size(r.size) + ')' : '')); }).catch(fail('Couldn’t open that file.'));
    } else if (act === 'fetch') {
      t.disabled = true;
      api('POST', '/memory/imports/browser', { source: state.view }).then(function () { state.view = 'home'; return refresh(); }).catch(fail('Couldn’t start that. Please try again.'));
    } else if (act === 'copy') {
      navigator.clipboard.writeText(state.prompt).then(function () { t.textContent = 'Copied'; setTimeout(function () { if (t.isConnected) t.textContent = 'Copy prompt'; }, 1600); })
        .catch(function () { state.error = 'Couldn’t copy. Select the prompt and copy it yourself.'; render(); });
    } else if (act === 'learn-text') {
      if (state.sending) return;
      state.sending = 'your notes'; state.error = ''; render();
      api('POST', '/memory/imports/text', { source: 'other', text: state.draft, label: state.label.trim() })
        .then(function () { state.sending = false; state.draft = ''; state.view = 'home'; return refresh(); })
        .catch(function (err) { state.sending = false; state.error = plain(err, 'Couldn’t send that. Please try again.'); render(); });
    } else if (act === 'retry') api('POST', '/memory/imports/' + id + '/retry').then(refresh).catch(fail('Couldn’t start that again.'));
    else if (act === 'fetch-again') {
      t.disabled = true;
      api('POST', '/memory/imports/' + id + '/fetch').then(refresh).catch(function (err) { fail('Couldn’t start that again.')(err); refresh(); });
    } else if (act === 'upload-instead') {
      // Their own upload replaces the stuck fetch once it has gone through.
      state.replaceId = id;
      if (!state.open) open(t.getAttribute('data-source')); else show(t.getAttribute('data-source'));
    }
    else if (act === 'ask-remove') { state.confirm = id; render(); }
    else if (act === 'cancel-confirm') { state.confirm = null; render(); }
    else if (act === 'remove' || act === 'forget') {
      state.confirm = null; delete state.seen[id];
      api('DELETE', '/memory/imports/' + id + (act === 'forget' ? '?forget=true' : '')).then(function () {
        if (act === 'forget' && state.opts.onDone) state.opts.onDone();
        return refresh();
      }).catch(fail('Couldn’t remove that.'));
    } else if (act === 'see') { close(); if (state.opts.onSee) state.opts.onSee(); }
    else if (act === 'open') open('home');
  }

  // ── polling, and telling the person when one finishes ────────────────
  function toast(text, action) {
    var host = document.getElementById('toasts');
    if (!host) return;
    var el = document.createElement('div');
    el.className = 'toast mi-toast';
    var span = document.createElement('span'); span.textContent = text; el.appendChild(span);
    if (action) {
      var b = document.createElement('button'); b.type = 'button'; b.className = 'mi-toast-btn'; b.textContent = action.label;
      b.addEventListener('click', function () { el.remove(); action.run(); });
      el.appendChild(b);
    }
    host.appendChild(el);
    setTimeout(function () { el.remove(); }, 9000);
  }

  function announce(list) {
    list.forEach(function (i) {
      var was = state.seen[i.id];
      state.seen[i.id] = i.status;
      if (!state.loaded || !was || was === i.status || isActive(i)) return;
      if (needsYou(i)) {
        toast('aanya needs you to finish bringing your ' + i.name + ' memory over.', { label: 'See what', run: function () { if (state.opts.onOpen) state.opts.onOpen(); open('home'); } });
        return;
      }
      if (i.status === 'done') {
        toast(i.saved > 0 ? 'aanya finished learning from ' + i.name + ': ' + i.saved + (i.saved === 1 ? ' thing' : ' things') + ' added to Memory.'
          : 'aanya finished reading your ' + i.name + ' history. Nothing new to add.',
          i.saved > 0 && state.opts.onSee ? { label: 'See them', run: state.opts.onSee } : null);
        if (state.opts.onDone) state.opts.onDone();
      } else if (i.status === 'failed') {
        toast('Bringing memory over from ' + i.name + ' didn’t finish. Open Memory to try again.', state.opts.onOpen ? { label: 'Open', run: function () { state.opts.onOpen(); open('home'); } } : null);
      }
    });
  }

  function schedule() {
    var live = state.imports.some(isActive);
    if (state.timer) { clearTimeout(state.timer); state.timer = null; }
    if (!live) return;
    state.timer = setTimeout(function () { state.tick += 1; refresh(); }, 3000);
  }

  function refresh() {
    return api('GET', '/memory/imports').then(function (d) {
      var list = (d && d.imports) || [];
      announce(list);
      state.imports = list; state.loaded = true;
      renderStrip();
      // Don't repaint under someone who is typing or reading the prompt.
      if (state.open && state.view === 'home') render();
      else if (state.open && state.view !== 'other' && !state.sending) render();
      schedule();
    }).catch(function () { schedule(); });
  }

  function open(view) {
    build();
    state.open = true;
    els.root.hidden = false;
    show(view || 'home');
    refresh();
    var x = els.view.querySelector('.mi-x'); if (x) x.focus();
  }
  function close() {
    state.open = false; state.error = ''; state.confirm = null;
    if (els.root) els.root.hidden = true;
  }
  function mount(opts) {
    state.opts = opts || {};
    if (state.opts.strip) state.opts.strip.addEventListener('click', onClick);
    refresh();
  }

  window.AanyaMemoryImport = { __installed: true, mount: mount, open: open, close: close, refresh: refresh,
    _state: state, _statusLine: statusLine, _pct: pct };
})();

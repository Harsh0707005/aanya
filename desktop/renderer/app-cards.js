/* desktop/renderer/app-cards.js — app work in the chat, the pure part.
 *
 * The brain says what it does with your apps in two activity lines (after the
 * usual "→" / "↳" / "┃ t1 …" prefixes):
 *
 *   using app <slug>: <App name> · <Action words>[ · <account name>]
 *   connect app <slug>: <App name>[ · <account name>]
 *
 * The first becomes a tidy step in the thoughts panel ("Using Gmail…"). The
 * second becomes a "Connect Gmail?" card under that message's answer. This
 * file owns the decisions — parsing, de-duplicating cards, removing the raw
 * Composio connect links from the answer the card replaces, which connect
 * call to make, and the card's state machine. app.js owns the DOM and the
 * requests (it reuses connectors-apps.js for the poller).
 *
 * No DOM, no network. Loaded as a classic script (window.AanyaAppCards) and as
 * a CommonJS module for scripts/test-app-cards.js.
 */
(function (root) {
  'use strict';

  var LOGO_BASE = 'https://logos.composio.dev/api/';
  var SLUG_RE = /^[a-z0-9][a-z0-9_-]*$/;
  var SEP = ' · ';   // " · "

  // ── parsing ───────────────────────────────────────────────────────────

  // Same prefixes app.js's parseActivityStep strips.
  function stripPrefixes(text) {
    return String(text == null ? '' : text)
      .replace(/\x1b\[[0-9;]*m/g, '')
      .replace(/^\s*[→➜]\s*/, '')
      .replace(/^\s*┃\s*t\d+\s+[^\s]*\s+(?=(?:using|connect) app\b)/i, '')
      .replace(/^\s*┃\s*t\d+\s+/, '')
      .replace(/^\s*↳\s*/, '')
      .trim();
  }

  function splitParts(rest) {
    return String(rest || '').split(/\s+·\s+/).map(function (p) { return p.trim(); });
  }

  // → { type: 'use', slug, app, action, account } |
  //   { type: 'connect', slug, app, account } | null
  function parseAppLine(text) {
    var s = stripPrefixes(text);
    var m = s.match(/^(using|connect) app ([A-Za-z0-9_-]+):\s*(.+)$/i);
    if (!m) return null;
    var slug = m[2].toLowerCase();
    if (!SLUG_RE.test(slug)) return null;
    var parts = splitParts(m[3]);
    var app = parts[0] || slug;
    if (m[1].toLowerCase() === 'using') {
      return {
        type: 'use',
        slug: slug,
        app: app,
        action: parts[1] || '',
        account: parts.slice(2).join(SEP) || null,
      };
    }
    return { type: 'connect', slug: slug, app: app, account: parts.slice(1).join(SEP) || null };
  }

  function lineText(item) {
    if (typeof item === 'string') return item;
    return item && typeof item.text === 'string' ? item.text : '';
  }

  // One card per app + account name (case-insensitive), first one wins.
  function cardKey(req) {
    return req.slug + '|' + String(req.account || '').toLowerCase();
  }

  function collectConnectRequests(items) {
    var out = [];
    var seen = {};
    for (var i = 0; i < (items || []).length; i++) {
      var p = parseAppLine(lineText(items[i]));
      if (!p || p.type !== 'connect') continue;
      var k = cardKey(p);
      if (seen[k]) continue;
      seen[k] = true;
      out.push(p);
    }
    return out;
  }

  function logoUrl(slug) {
    var s = String(slug || '').toLowerCase();
    return SLUG_RE.test(s) ? LOGO_BASE + encodeURIComponent(s) : '';
  }

  // ── words ─────────────────────────────────────────────────────────────

  function usePhrase(p) { return 'Using ' + (p && p.app ? p.app : 'your app') + '…'; }
  function connectPhrase(p) { return 'Asking to connect ' + (p && p.app ? p.app : 'an app') + '…'; }
  function cardTitle(req) { return 'Connect ' + req.app + (req.account ? ' as ' + req.account : '') + '?'; }
  function cardNeedLine(req) { return 'aanya needs access to your ' + req.app + ' for this.'; }
  function connectedLine(req) { return req.app + (req.account ? ' (' + req.account + ')' : '') + ' is connected'; }
  function dismissedLine(req) { return req.app + ' not connected'; }
  function continueText(req) { return 'Connected ' + req.app + ', go ahead.'; }

  // ── the answer: drop raw connect links the card replaces ──────────────

  var LINK_URL = 'https?:\\/\\/connect\\.composio\\.dev\\/link\\/[^\\s)>\\]"\']*';

  function removeLinks(line) {
    return line
      // [text](https://connect.composio.dev/link/…)
      .replace(new RegExp('\\[([^\\]]*)\\]\\(\\s*' + LINK_URL + '\\s*\\)', 'gi'), '')
      // <https://connect.composio.dev/link/…>
      .replace(new RegExp('<\\s*' + LINK_URL + '\\s*>', 'gi'), '')
      // bare URLs
      .replace(new RegExp(LINK_URL, 'gi'), '');
  }

  // A short line that only told the user to use the link ("Open this link:",
  // "Click here to connect.") means nothing once the link is gone.
  var POINTER_RE = /^(?:please\s+)?(?:open|click|tap|visit|follow)\b.*$|\b(?:link|here|below|url)\b\s*[:.]?$/i;

  function stripConnectLinks(md) {
    var s = String(md == null ? '' : md);
    if (!new RegExp(LINK_URL, 'i').test(s)) return s;
    var out = [];
    var lines = s.split('\n');
    for (var i = 0; i < lines.length; i++) {
      var before = lines[i];
      var line = removeLinks(before);
      if (line === before) { out.push(line); continue; }
      var m = line.match(/^(\s*(?:[-*+]|\d+[.)])\s+)?(.*)$/);
      var bullet = m[1] || '';
      var t = m[2]
        // a dangling "link:" / "sign-in link -" fragment
        .replace(/\b(?:sign[- ]?in |connect(?:ion)? |authori[sz]ation )?links?\s*[:\-–—]\s*(?=$|[.,;)])/gi, '')
        .replace(/\s*\(\s*\)/g, '')
        .replace(/[ \t]{2,}/g, ' ')
        .replace(/\s+([.,;:!?])/g, '$1')
        .replace(/([:\-–—])\s*([.,;])/g, '$2')
        .trim();
      // Nothing but punctuation left, or only a pointer at the link: drop it.
      if (!/[A-Za-z0-9]/.test(t)) continue;
      if (t.split(/\s+/).length <= 8 && POINTER_RE.test(t.replace(/[.:]+$/, ''))) continue;
      // A sentence that ended "…: <link>" now ends with the colon.
      t = t.replace(/\s*[:\-–—]$/, bullet ? '' : '.');
      out.push(bullet + t);
    }
    return out.join('\n').replace(/\n{3,}/g, '\n\n').trim();
  }

  // ── which connect call to make ────────────────────────────────────────
  // `app` is a normalized app (connectors-apps.js normalizeApp). Returns:
  //   { kind: 'already' }                         — nothing to do
  //   { kind: 'reconnect', accountId, name }      — body { account_id }
  //   { kind: 'new', name }                       — body { name }
  //   { kind: 'first' }                           — body {}
  function findAccount(app, name) {
    if (!name) return null;
    var lower = String(name).toLowerCase();
    var list = (app && app.accounts) || [];
    for (var i = 0; i < list.length; i++) if (String(list[i].name).toLowerCase() === lower) return list[i];
    return null;
  }

  function planConnect(app, accountName) {
    if (accountName) {
      var acc = findAccount(app, accountName);
      if (acc && acc.status === 'connected') return { kind: 'already', accountId: acc.id, name: acc.name };
      if (acc) return { kind: 'reconnect', accountId: acc.id, name: acc.name };
      return { kind: 'new', name: String(accountName) };
    }
    if (app && app.status === 'connected') return { kind: 'already' };
    // No name and something unfinished: finish the first account that needs it.
    var list = (app && app.accounts) || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].status !== 'connected') return { kind: 'reconnect', accountId: list[i].id, name: list[i].name };
    }
    return { kind: 'first' };
  }

  function planBody(plan) {
    if (!plan) return {};
    if (plan.kind === 'reconnect') return { account_id: plan.accountId };
    if (plan.kind === 'new') return { name: plan.name };
    return {};
  }

  // Is what the card asks for already connected? (history cards open Connected)
  function isConnectedFor(app, accountName) {
    if (!app) return false;
    if (accountName) {
      var acc = findAccount(app, accountName);
      return !!(acc && acc.status === 'connected');
    }
    return app.status === 'connected';
  }

  // ── the card's state machine ──────────────────────────────────────────
  // offer → checking → (keyhint →) opening → waiting → connected
  //                                               ↘ timeout | failed → (retry) checking
  // Cancel goes back to offer; "Not now" collapses to dismissed (Connect
  // re-opens the offer). error is a request that failed before the link opened.

  var TRANSITIONS = {
    offer: { connect: 'checking', dismiss: 'dismissed', already: 'connected' },
    checking: { keyhint: 'keyhint', open: 'opening', already: 'connected', error: 'error', cancel: 'offer' },
    keyhint: { open: 'opening', cancel: 'offer', dismiss: 'dismissed' },
    opening: { waiting: 'waiting', error: 'error', cancel: 'offer' },
    waiting: { connected: 'connected', timeout: 'timeout', failed: 'failed', cancel: 'offer' },
    timeout: { retry: 'checking', cancel: 'offer', dismiss: 'dismissed' },
    failed: { retry: 'checking', cancel: 'offer', dismiss: 'dismissed' },
    error: { retry: 'checking', cancel: 'offer', dismiss: 'dismissed' },
    dismissed: { reopen: 'offer', already: 'connected' },
    connected: {},
  };

  function next(phase, event) {
    var t = TRANSITIONS[phase];
    return (t && t[event]) || phase;
  }

  // What the card offers in each phase (app.js renders exactly these).
  var BUTTONS = {
    offer: ['connect', 'dismiss'],
    checking: [],
    keyhint: ['continue', 'cancel'],
    opening: [],
    waiting: ['reopen', 'cancel'],
    timeout: ['retry', 'dismiss'],
    failed: ['retry', 'dismiss'],
    error: ['retry', 'dismiss'],
    dismissed: ['reopen'],
    connected: ['continue-chat'],
  };

  function buttonsFor(phase) { return (BUTTONS[phase] || []).slice(); }

  var api = {
    parseAppLine: parseAppLine,
    stripPrefixes: stripPrefixes,
    collectConnectRequests: collectConnectRequests,
    cardKey: cardKey,
    logoUrl: logoUrl,
    usePhrase: usePhrase,
    connectPhrase: connectPhrase,
    cardTitle: cardTitle,
    cardNeedLine: cardNeedLine,
    connectedLine: connectedLine,
    dismissedLine: dismissedLine,
    continueText: continueText,
    stripConnectLinks: stripConnectLinks,
    findAccount: findAccount,
    planConnect: planConnect,
    planBody: planBody,
    isConnectedFor: isConnectedFor,
    next: next,
    buttonsFor: buttonsFor,
    TRANSITIONS: TRANSITIONS,
  };
  root.AanyaAppCards = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : this);

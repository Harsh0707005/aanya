/* desktop/renderer/onboarding-model.js — pure helpers for first-run setup.
 *
 * No DOM, no network: onboarding.js owns rendering and requests, this file
 * owns the decisions — the steps, the "what do you want help with" choices,
 * which apps to put in front of someone given those choices, the starter
 * prompts at the end, and the sentence that becomes a memory. Loaded as a
 * classic script (window.AanyaOnboardingModel) and as a CommonJS module for
 * scripts/test-onboarding-model.js, like connectors-apps.js.
 */
(function (root) {
  'use strict';

  // "Mac", "PC" or "computer" for the person's own machine.
  var DEVICE = (root.AanyaDevice && root.AanyaDevice.word) || 'Mac';

  // The steps, in order. `id` is what the rail, the state and the tests use.
  var STEPS = [
    { id: 'welcome', label: 'Welcome' },
    { id: 'interests', label: 'What you need' },
    { id: 'apps', label: 'Your apps' },
    { id: 'access', label: 'Screen & browser' },
    { id: 'how', label: 'How she works' },
    { id: 'done', label: 'Ready' },
  ];

  // What a person might want help with. Each choice carries the apps worth
  // showing first (Composio slugs, best first) and the prompts to suggest at
  // the end. `needs` on a prompt names the app it only makes sense with.
  var INTERESTS = [
    {
      id: 'email', label: 'Email & calendar', sub: 'Inbox triage, replies, scheduling',
      icon: 'mail', apps: ['gmail', 'googlecalendar', 'outlook', 'calendly', 'cal'],
      prompts: [
        { text: 'What needs a reply in my inbox today?', needs: 'gmail' },
        { text: 'What needs a reply in my inbox today?', needs: 'outlook' },
        { text: 'What’s on my calendar this week?', needs: 'googlecalendar' },
        { text: 'Draft a polite follow-up to an email I never got a reply to' },
      ],
    },
    {
      id: 'docs', label: 'Writing & documents', sub: 'Notes, docs, drafts, summaries',
      icon: 'fileText', apps: ['notion', 'googledocs', 'googledrive', 'one_drive', 'dropbox'],
      prompts: [
        { text: 'Summarise my most recent Notion page in three bullets', needs: 'notion' },
        { text: 'Find my latest document in Drive and tell me what it covers', needs: 'googledrive' },
        { text: 'Write a one-page summary of a topic I give you, in my voice' },
      ],
    },
    {
      id: 'code', label: 'Coding & projects', sub: 'Repos, issues, builds, deploys',
      icon: 'fileCode', apps: ['github', 'linear', 'jira', 'bitbucket', 'sentry', 'supabase'],
      prompts: [
        { text: 'What’s open and assigned to me on GitHub?', needs: 'github' },
        { text: 'List my active Linear issues by priority', needs: 'linear' },
        { text: 'Set up a new project folder on my ' + DEVICE + ' with a git repo and a README' },
      ],
    },
    {
      id: 'team', label: 'Team chat', sub: 'Slack, Teams, Discord',
      icon: 'chat', apps: ['slack', 'microsoft_teams', 'discord'],
      prompts: [
        { text: 'Catch me up on what I missed in Slack today', needs: 'slack' },
        { text: 'What did my team post in Teams this morning?', needs: 'microsoft_teams' },
        { text: 'Write a short update to my team about what I shipped this week' },
      ],
    },
    {
      id: 'customers', label: 'Customers & sales', sub: 'CRM, payments, campaigns',
      icon: 'chart', apps: ['hubspot', 'salesforce', 'attio', 'stripe', 'shopify', 'mailchimp'],
      prompts: [
        { text: 'Which HubSpot deals haven’t moved in two weeks?', needs: 'hubspot' },
        { text: 'How much did I take in on Stripe this month?', needs: 'stripe' },
        { text: 'Research a company I name and give me a one-paragraph brief' },
      ],
    },
    {
      id: 'web', label: 'Research & the web', sub: 'Look things up, compare, keep watch',
      icon: 'globe', apps: ['youtube', 'reddit', 'linkedin'],
      prompts: [
        { text: 'Compare the three best options for something I describe, with prices' },
        { text: 'Watch a web page I give you and tell me when it changes' },
        { text: 'What are people saying on Reddit about a product I name?', needs: 'reddit' },
      ],
    },
    {
      id: 'mac', label: 'Running my ' + DEVICE, sub: 'Files, apps, settings, cleanup',
      icon: 'folder', apps: [],
      prompts: [
        { text: 'What’s taking up the most space in my Downloads folder?' },
        { text: 'Open the apps I use every morning' },
        { text: 'Tidy my Desktop into folders by file type' },
      ],
    },
    {
      id: 'routine', label: 'Things on a schedule', sub: 'Reminders, daily briefs, monitors',
      icon: 'calendar', apps: [],
      prompts: [
        { text: 'Every weekday at 8, brief me on my day' },
        { text: 'Remind me at 4pm to send the invoice' },
        { text: 'Tell me the moment a new email arrives from my manager', needs: 'gmail' },
      ],
    },
  ];

  // Shown when nothing was picked (or nothing picked names an app).
  var DEFAULT_APPS = ['gmail', 'googlecalendar', 'slack', 'notion', 'github', 'googledrive', 'outlook', 'linear'];

  var GENERIC_PROMPTS = [
    { text: 'What can you do for me?' },
    { text: 'Find the best-rated coffee grinder under $100 and tell me why' },
    { text: 'Remind me every Friday at 5 to plan next week' },
  ];

  function byId(list) {
    var out = {};
    for (var i = 0; i < list.length; i++) out[list[i].id] = list[i];
    return out;
  }
  var INTEREST_BY_ID = byId(INTERESTS);
  var STEP_BY_ID = byId(STEPS);

  function stepIndex(id) {
    for (var i = 0; i < STEPS.length; i++) if (STEPS[i].id === id) return i;
    return -1;
  }

  // Only ids we know, in the order they were picked (the first choice is the
  // strongest signal), no repeats.
  function normalizeInterests(ids) {
    var out = [];
    var seen = {};
    for (var i = 0; i < (Array.isArray(ids) ? ids.length : 0); i++) {
      var id = String(ids[i] || '').trim();
      if (!INTEREST_BY_ID[id] || seen[id]) continue;
      seen[id] = true;
      out.push(id);
    }
    return out;
  }

  // The apps to show on the apps step, best first. `apps` is the catalogue
  // page (popularity order, the person's connected apps first). Interest apps
  // come first (by how early the interest was picked and how early the app
  // is listed for it), then the defaults, then catalogue order; connected
  // apps keep their place so a returning person sees them ticked. Apps that
  // need a pasted API key are left to the Connectors tab: in a first-run
  // flow they would only stall people.
  function rankApps(apps, interests, opts) {
    var limit = (opts && opts.limit) || 8;
    var picked = normalizeInterests(interests);
    var want = {};
    var order = 0;
    picked.forEach(function (id) {
      INTEREST_BY_ID[id].apps.forEach(function (slug) {
        if (want[slug] === undefined) want[slug] = order++;
      });
    });
    DEFAULT_APPS.forEach(function (slug) {
      if (want[slug] === undefined) want[slug] = 1000 + order++;
    });
    var rows = [];
    for (var i = 0; i < (apps || []).length; i++) {
      var a = apps[i];
      if (!a || !a.slug || a.connect === 'api_key' || a.no_auth) continue;
      var w = want[a.slug];
      rows.push({ app: a, key: (w === undefined ? 5000 : w) * 10000 + i });
    }
    rows.sort(function (x, y) { return x.key - y.key; });
    return rows.slice(0, limit).map(function (r) { return r.app; });
  }

  // Three prompts to try, favouring apps that are actually connected.
  function starterPrompts(interests, connectedSlugs, opts) {
    var limit = (opts && opts.limit) || 3;
    var connected = {};
    (connectedSlugs || []).forEach(function (s) { connected[String(s)] = true; });
    var picked = normalizeInterests(interests);
    var out = [];
    var seen = {};
    function take(list, requireConnected) {
      for (var i = 0; i < list.length && out.length < limit; i++) {
        var p = list[i];
        if (!p || !p.text || seen[p.text]) continue;
        if (p.needs && !connected[p.needs]) continue;
        if (requireConnected && !p.needs) continue;
        seen[p.text] = true;
        out.push({ text: p.text, needs: p.needs || null });
      }
    }
    // Round one: prompts that use a connected app; round two: the rest.
    picked.forEach(function (id) { take(INTEREST_BY_ID[id].prompts, true); });
    picked.forEach(function (id) { take(INTEREST_BY_ID[id].prompts, false); });
    // Nothing picked, or not enough: top up from every interest, then generic.
    INTERESTS.forEach(function (it) { take(it.prompts, true); });
    take(GENERIC_PROMPTS, false);
    INTERESTS.forEach(function (it) { take(it.prompts, false); });
    return out.slice(0, limit);
  }

  // What goes into memory about the choice, or null when nothing was picked.
  function interestsSentence(interests) {
    var picked = normalizeInterests(interests);
    if (!picked.length) return null;
    var labels = picked.map(function (id) { return INTEREST_BY_ID[id].label.toLowerCase().replace(/\s*&\s*/g, ' and '); });
    var list = labels.length === 1 ? labels[0]
      : labels.slice(0, -1).join(', ') + ' and ' + labels[labels.length - 1];
    return 'Mainly wants aanya’s help with: ' + list + '.';
  }

  // macOS media-access status, in plain words.
  var PERMISSION_LABELS = {
    granted: 'Allowed',
    denied: 'Turned off for aanya',
    restricted: 'Not allowed on this ' + DEVICE,
    'not-determined': 'Not asked yet',
    unknown: 'Unknown',
  };
  function permissionLabel(status) {
    var s = String(status || 'unknown');
    return PERMISSION_LABELS[s] || PERMISSION_LABELS.unknown;
  }

  function firstName(user) {
    var u = user || {};
    var name = String(u.display_name || u.name || '').trim();
    if (name && !/^(owner|admin|user|me|test)$/i.test(name)) return name.split(/\s+/)[0];
    var email = String(u.email || '').trim();
    var local = email.split('@')[0] || '';
    local = local.replace(/[._\-+]+.*$/, '');
    if (local && !/^\d+$/.test(local) && !/^(owner|admin|user|me|test|hello|hi|info|contact)$/i.test(local)) {
      return local.charAt(0).toUpperCase() + local.slice(1);
    }
    return '';
  }

  // The last step's one-line recap.
  function summary(ctx) {
    var n = (ctx && ctx.connectedCount) || 0;
    var parts = [];
    parts.push(n === 0 ? 'No apps connected yet' : n === 1 ? '1 app connected' : n + ' apps connected');
    if (ctx && ctx.voiceOn) parts.push('voice on');
    if (ctx && ctx.screenAllowed) parts.push('screen allowed');
    return parts.join(' · ');
  }

  var api = {
    STEPS: STEPS,
    INTERESTS: INTERESTS,
    DEFAULT_APPS: DEFAULT_APPS,
    STEP_BY_ID: STEP_BY_ID,
    INTEREST_BY_ID: INTEREST_BY_ID,
    stepIndex: stepIndex,
    normalizeInterests: normalizeInterests,
    rankApps: rankApps,
    starterPrompts: starterPrompts,
    interestsSentence: interestsSentence,
    permissionLabel: permissionLabel,
    firstName: firstName,
    summary: summary,
  };
  root.AanyaOnboardingModel = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : this);

/* aanya desktop — the plain vocabulary the default (non-developer) UI speaks.
 *
 * One place that turns internal names into words a non-technical person reads:
 *   - what aanya is doing right now ("Looking through your files…"), from a
 *     raw tool name or a raw progress line ("using tool: run_shell(ls …)")
 *   - what state a piece of background work is in: Working / Done /
 *     Didn't finish / Stopped — never "running", "?", "queued" or a task id.
 *
 * Shared by app.js (chat, task cards, chips) and office.js (characters,
 * hover cards), so every surface uses the same words. Developer mode keeps
 * showing the raw names; this file is only for the default view.
 */
(function (root) {
  'use strict';

  // Tool name → a calm "what she's doing" sentence. Unknown tools fall back
  // by family (browser_*, *_integration) and then to a neutral line, so a
  // tool aanya builds for herself later still reads naturally.
  const TOOL_PHRASES = {
    // Neutral on purpose: for the owner these run on the server, for others
    // on their computer, and a refused call ran nowhere at all.
    run_shell: 'Running a command…',
    terminal: 'Running a command…',
    wait_for: 'Waiting for something to finish…',
    read_file: 'Reading a file…',
    view_image: 'Looking at an image…',
    send_file: 'Getting a file ready…',
    edit_file: 'Making the changes…',
    make_image: 'Making the picture…',
    make_file: 'Finishing your document…',
    everyday: 'Looking that up…',
    lookup: 'Looking that up…',
    web_search: 'Searching the web…',
    web_fetch: 'Reading a web page…',
    web_api_call: 'Checking a website…',
    web_api_probe: 'Checking a website…',
    browser_navigate: 'Opening a web page…',
    browser_snapshot: 'Reading a web page…',
    browser_click: 'Clicking through a web page…',
    browser_type: 'Filling in a web page…',
    browser_fill_form: 'Filling in a form…',
    browser_select_option: 'Filling in a form…',
    browser_file_upload: 'Uploading a file…',
    browser_wait_for: 'Waiting for the page…',
    cursor_agent: 'Writing code…',
    claude_code: 'Writing code…',
    create_tool: 'Learning a new skill…',
    consult: 'Getting a second opinion…',
    remember: 'Making a note…',
    update_memory: 'Updating a note…',
    forget: 'Updating a note…',
    search_memory: 'Checking what I remember…',
    task_note: 'Making a note…',
    task_progress: 'Working on it…',
    start_task: 'Getting a helper started…',
    resume_task: 'Picking up where we left off…',
    list_tasks: 'Checking on things in progress…',
    task_status: 'Checking on things in progress…',
    cancel_task: 'Stopping something…',
    schedule_task: 'Setting that up for later…',
    list_schedules: 'Checking what’s scheduled…',
    cancel_schedule: 'Updating your schedule…',
    update_schedule: 'Updating your schedule…',
    manage_watchers: 'Setting up a watch…',
    screen_capture: 'Looking at your screen…',
    screen_snip: 'Looking at your screen…',
    desktop_control: 'Using an app on your Mac…',
    composio_search_tools: 'Looking up the right app action…',
    composio_get_tool_schemas: 'Checking what the app needs…',
    composio_manage_connections: 'Connecting your app…',
    app_accounts: 'Connecting your app…',
    composio_multi_execute_tool: 'Working in your apps…',
    composio_remote_bash_tool: 'Working through the results…',
    composio_remote_workbench: 'Working through the results…',
    aws_integration: 'Checking your cloud servers…',
    whatsapp_local: 'Reading your messages…',
    teams_local: 'Reading your messages…',
    learn_mode: 'Learning from you…',
    site_note: 'Making a note about a website…',
    get_tool_schema: 'Getting ready…',
    // The names publicLine uses in place of internal ones.
    find_app_action: 'Looking up the right app action…',
    check_app_action: 'Checking what the app needs…',
    connect_app: 'Connecting your app…',
    app_action: 'Working in your apps…',
    process_results: 'Working through the results…',
    code_helper: 'Writing code…',
    get_ready: 'Getting ready…',
    learn_a_new_skill: 'Learning a new skill…',
    second_opinion: 'Getting a second opinion…',
    open_browser: 'Opening the browser…',
    browser_connect: 'Opening the browser…',
  };

  function toolPhrase(name) {
    const n = String(name || '').trim().toLowerCase();
    if (!n) return 'Working on it…';
    if (TOOL_PHRASES[n]) return TOOL_PHRASES[n];
    if (n.startsWith('browser_')) return 'Using a web page…';
    if (n.endsWith('_integration')) {
      const svc = n.replace(/_integration$/, '').replace(/_/g, ' ');
      return `Checking ${svc.charAt(0).toUpperCase()}${svc.slice(1)}…`;
    }
    return 'Working on it…';
  }

  function stripAnsi(s) {
    return (root.AanyaText && root.AanyaText.stripAnsi)
      ? root.AanyaText.stripAnsi(s)
      : String(s || '').replace(/\x1b\[[0-9;]*m/g, '');
  }

  // A raw progress line → a phrase, or '' when the line says nothing worth
  // showing a person (a "tool done" tick, a sub-step of a coding agent…).
  function stepPhrase(line) {
    const s = stripAnsi(String(line == null ? '' : line)).trim();
    if (!s) return '';
    let m = /using tool:\s*([A-Za-z0-9_.-]+)/i.exec(s);
    if (m) return toolPhrase(m[1]);
    m = /^\s*(?:[→➜]\s*)?using\s+([A-Za-z0-9_.-]+)/i.exec(s);
    if (m && /_/.test(m[1])) return toolPhrase(m[1]);
    if (/thinking/i.test(s)) return 'Thinking it through…';
    if (/running \d+ tool calls in parallel/i.test(s)) return 'Doing a few things at once…';
    if (/wrapping up|finali[sz]ing|writing the final/i.test(s)) return 'Wrapping up…';
    return '';
  }

  // ── What may be shown at all ────────────────────────────────────────────
  // Same rules as the brain's orchestrator/public_surface.py scrub_line, so
  // even the developer-mode step list never shows which model is thinking,
  // token/cache/timing accounting, internal tool or partner names, raw tool
  // output, file paths, local addresses or the manager steering a helper.
  // Returns '' for a line that is only internal bookkeeping.
  // Any AI provider or model family (not one in particular), plus internal
  // partners. Lines reaching other users are also cleaned by the brain, which
  // additionally hides whatever provider/model it is configured with.
  const VENDOR = /(?<![\w-])(?:deep\s?seek[\w.-]*|anthropic|claude(?:[\s_-]?code)?|openai|open\s?ai|chat\s?gpt|gpt[-\s]?\d[\w.-]*|o[134](?:-mini|-pro)?|gemini[\w.-]*|google\s+ai|vertex(?:\s+ai)?|x\.?ai|grok[\w.-]*|mistral[\w.-]*|mixtral[\w.-]*|llama[\w.-]*|qwen[\w.-]*|groq|openrouter|together\s?ai|fireworks(?:\s?ai)?|perplexity|cohere|kimi[\w.-]*|moonshot|minimax|glm[\w.-]*|zhipu|bedrock|azure\s+openai|hugging\s?face|ollama|elevenlabs|eleven\s?labs|whisper[\w.-]*|\w+Provider|composio|playwright|mcp|cursor[\s_-]?agent|cursor[\s_-]?cli)(?![\w-])/gi;
  const TOOL_ALIASES = [
    [/composio[\s_]+search[\s_]+tools?/gi, 'find app action'],
    [/composio[\s_]+get[\s_]+tool[\s_]+schemas?/gi, 'check app action'],
    [/composio[\s_]+manage[\s_]+connections?/gi, 'connect app'],
    [/composio[\s_]+multi[\s_]+execute[\s_]+tools?/gi, 'app action'],
    [/composio[\s_]+remote[\s_]+(?:bash[\s_]+tool|workbench)/gi, 'process results'],
    [/cursor[\s_-]+agent|claude[\s_-]+code/gi, 'code helper'],
    [/get[\s_]+tool[\s_]+schema/gi, 'get ready'],
    [/create[\s_]+tool/gi, 'learn a new skill'],
    [/\bconsult\b/gi, 'second opinion'],
    [/browser[\s_]+connect/gi, 'open browser'],
  ];
  const DROP = /⏱|\bmodel call\b|\btokens? this run\b|\bcached\)|\bcontext ready\b|^\W*manager:|\bsteered\b|delivered your thought|reviewing your progress|\bindependent review\b|\bprompt cache\b|\binput tokens?\b/i;
  const PATH = /(?:~|\/(?:Users|home|opt|var|tmp|private|etc|srv|root))\/[^\s,;)\]'"]*/g;
  const LOCAL_URL = /\bhttps?:\/\/(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\])(?::\d+)?[^\s,;)]*/gi;
  const PORT_HOST = /\b(?:127\.0\.0\.1|localhost)(?::\d+)?\b/gi;

  function safeArgs(args) {
    const keep = [];
    for (const key of ['query', 'q', 'url']) {
      const m = new RegExp(`(?:^|[,(\\s])${key}=([^,)]+)`, 'i').exec(String(args || ''));
      if (!m) continue;
      let val = m[1].trim().replace(/^['"]|['"]$/g, '');
      if (key === 'url') {
        const hm = /^https?:\/\/([^/\s]+)/i.exec(val);
        val = hm ? hm[1] : '';
        if (/^(127\.0\.0\.1|localhost)/i.test(val)) val = '';
      }
      if (val) keep.push(`${key}=${val}`);
    }
    return keep.join(', ');
  }

  function publicLine(line) {
    let text = stripAnsi(String(line == null ? '' : line));
    if (!text.trim() || DROP.test(text)) return '';
    if (/(?:^|\s|[→┃])\s*note:/i.test(text)) {
      // Her own words: kept, minus internal plumbing names, paths, addresses.
      // The word swap never touches a URL (a sign-in link's host stays whole).
      return text.replace(/https?:\/\/[^\s<>()\[\]"']+|\bcomposio\b/gi, (m) => (/^https?:/i.test(m) ? m : 'apps')).replace(PATH, '').replace(LOCAL_URL, '').replace(/[ \t]{2,}/g, ' ').trimEnd();
    }
    text = text.replace(/\bthinking\s*\([^)]*\)/gi, 'thinking');
    if (/↳\s*(?:cursor|claude)/i.test(text)) return text.replace(/↳.*$/, '↳ working on the code');
    const isToolLine = /using tool:/i.test(text);
    for (const [re, word] of TOOL_ALIASES) text = text.replace(re, isToolLine ? word.replace(/ /g, '_') : word);
    text = text.replace(/using tool:\s*([A-Za-z0-9_.-]+)\s*(?:\((.*)\))?/i, (_, name, args) => {
      const a = safeArgs(args || '');
      return `using tool: ${name}${a ? `(${a})` : ''}`;
    });
    text = text.replace(/\b(done|failed)\s+[—-]\s+.*$/i, '$1');
    text = text.replace(/(✗\s*tool\s+\S+\s+failed)\b.*$/i, '$1');
    text = text.replace(LOCAL_URL, '').replace(PATH, '').replace(PORT_HOST, '');
    text = text.replace(VENDOR, (m) => (/^composio/i.test(m) ? 'apps' : ''));
    text = text.replace(/\(\s*\)/g, '').replace(/[ \t]{2,}/g, ' ').trimEnd();
    return text.replace(/[\s·\-—:→]/g, '') ? text : '';
  }

  // Background-work status → one of the four words the UI uses.
  // `fromHistory`: a record the app saved earlier for work the server no
  // longer reports — it is not running any more.
  function statusWord(status, fromHistory) {
    const s = String(status == null ? '' : status).trim().toLowerCase();
    if (s === 'done' || s === 'finished' || s === 'completed') return 'Done';
    if (s === 'failed' || s === 'error' || s === 'interrupted') return 'Didn’t finish';
    if (s === 'cancelled' || s === 'canceled' || s === 'stopped') return 'Stopped';
    if (fromHistory) return 'Stopped';
    return 'Working';
  }

  // CSS class for the matching pill colour (reuses the existing status-pill
  // colour names so no new palette is needed).
  function statusClass(status, fromHistory) {
    const w = statusWord(status, fromHistory);
    if (w === 'Done') return 'done';
    if (w === 'Didn’t finish') return 'failed';
    if (w === 'Stopped') return 'cancelled';
    return 'running';
  }

  // One friendly sentence for an error, allow-list based (same shapes as
  // lib/api.js humanizeError, which main uses). A message that is already
  // one of these friendly sentences passes through; anything unrecognised
  // gets the calm fallback. The raw text is never returned.
  const FRIENDLY_ERROR_RE = /^(Something went wrong|aanya is busy|aanya couldn’t|aanya couldn't|Couldn’t reach aanya|Couldn't reach aanya|aanya hit a temporary|That file is too large|That couldn’t be found|Your sign-in expired|Too many tries|You're offline|Can't reach aanya|The reply was cut off)/;

  function friendlyError(raw, fallback) {
    const generic = fallback || 'Something went wrong — please try again.';
    const s = String(raw || '').trim();
    if (!s) return generic;
    if (FRIENDLY_ERROR_RE.test(s)) return s;
    // A model provider out of credits / over its spending limit is the AI
    // service's problem, never the person's sign-in.
    if (/used all available credits|spending limit|insufficient.*(credit|balance)|prepayment credits|insufficient_quota|payment required|billing/i.test(s))
      return 'aanya couldn’t get an answer: the AI model is out of credits right now.';
    if (/\b429\b|rate.?limit|resource_exhausted|\bquota\b|too many requests|overloaded/i.test(s))
      return 'aanya is busy right now — please try again in a little while.';
    // Sign-in is decided by aanya's own HTTP status (401), never guessed from an
    // error's wording: a "403" inside a model provider's error is not about you.
    if (/sign-in expired/i.test(s))
      return 'Your sign-in expired. Please sign in again.';
    if (/failed to fetch|load failed|networkerror|network error|err_|econnrefused|enotfound|eai_again|getaddrinfo|socket hang up|fetch failed|aborted/i.test(s))
      return 'Couldn’t reach aanya right now — please try again in a moment.';
    if (/\b5\d\d\b|internal server error|timed?\s?out|timeout|bad gateway|service unavailable|connection reset|econnreset/i.test(s))
      return 'aanya hit a temporary problem — please try again.';
    return generic;
  }

  function isDevMode() {
    return !!(root.document && root.document.body && root.document.body.classList.contains('dev-mode'));
  }

  const api = { toolPhrase, stepPhrase, statusWord, statusClass, friendlyError, isDevMode, publicLine, TOOL_PHRASES };
  root.AanyaPlain = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);

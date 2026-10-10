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
    run_shell: 'Working on your Mac…',
    terminal: 'Working on your Mac…',
    wait_for: 'Waiting for something to finish…',
    read_file: 'Reading a file…',
    view_image: 'Looking at an image…',
    send_file: 'Getting a file ready…',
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
    if (/\b429\b|rate.?limit|resource_exhausted|\bquota\b|too many requests|overloaded|insufficient.*(credit|balance)/i.test(s))
      return 'aanya is busy right now — please try again in a little while.';
    if (/\b401\b|\b403\b|unauthorized|sign-in expired/i.test(s))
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

  const api = { toolPhrase, stepPhrase, statusWord, statusClass, friendlyError, isDevMode, TOOL_PHRASES };
  root.AanyaPlain = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);

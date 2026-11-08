'use strict';
// The chat's work log (renderer/worklog.js): milestones, her own notes,
// helper rows, the live line, and the folded summary — in plain words.
const assert = require('assert');

// A minimal stand-in for the page: enough for WorkLog to build its element.
function fakeEl() {
  const classes = new Set();
  return {
    className: '', hidden: false, innerHTML: '',
    classList: { toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)), contains: (c) => classes.has(c) },
    querySelector: () => ({ addEventListener() {} }),
    querySelectorAll: () => [],
  };
}
global.window = global;
global.document = { createElement: fakeEl, querySelectorAll: () => [] };
global.AanyaPlain = require('../renderer/plain-words.js');
require('../renderer/worklog.js');
clearInterval(global.__aanyaWorklogClock);
const { WorkLog, pastPhrase, stepDetail, countPhrase, noteText, helperLogTool } = global.AanyaWorkLog;

const tool = (name, args = '') => ({ kind: 'tool', name, args, raw: `→ using tool: ${name}(${args})` });

// phrases
assert.strictEqual(pastPhrase('Searching the web…'), 'Searched the web');
assert.strictEqual(pastPhrase('Reading a web page…'), 'Read a web page');
assert.strictEqual(countPhrase('Read a web page', 3), 'Read 3 web pages');
assert.strictEqual(stepDetail('web_search', 'query=amperity customer data platform'), 'amperity customer data platform');
assert.strictEqual(stepDetail('browser_navigate', 'url=https://www.amperity.com/pricing'), 'amperity.com');
assert.strictEqual(stepDetail('run_shell', 'command=rm -rf /tmp/x'), '', 'never shows raw commands');
assert.strictEqual(noteText('→ note: Nothing under £80. Checking Skyscanner next.'), 'Nothing under £80. Checking Skyscanner next.');
assert.strictEqual(noteText('  ┃ t1 flights  note: Found it.'), 'Found it.');
assert.strictEqual(helperLogTool('using web search...'), 'web_search');
console.log('PASS  plain phrases, details, notes');

// a live run: steps merge, notes interleave, live line shows the current step
const wl = new WorkLog({ startedAt: Date.now() - 5000 });
wl.step(tool('web_search', 'query=amperity'));
wl.step(tool('web_fetch', 'url=https://amperity.com'));
wl.step(tool('web_fetch', 'url=https://snowflake.com'));
wl.step(null, '→ note: Their site is light on pricing — checking reviews next.');
wl.step(tool('web_fetch', 'url=https://g2.com'));
assert.deepStrictEqual(wl.items.map((i) => i.type), ['step', 'step', 'note']);
assert.strictEqual(wl.items[1].base, 'Read a web page');
assert.strictEqual(wl.items[1].count, 2);
assert.match(wl.el.innerHTML, /Searched the web/);
assert.match(wl.el.innerHTML, /Read 2 web pages/);
assert.match(wl.el.innerHTML, /checking reviews next/);
assert.match(wl.el.innerHTML, /class="wl-live"[\s\S]*Reading a web page[\s\S]*g2\.com/);
assert.ok(!/web_fetch|using tool/.test(wl.el.innerHTML), 'no tool names reach the person');
console.log('PASS  live run: milestones, her note, live line');

// helpers: a row each, their own steps update their row, not the main line
wl.task({ task_id: 't1', title: 'Compare pricing', status: 'running' });
wl.task({ task_id: 't2', title: 'Find the founders', status: 'running' });
wl.step(tool('web_search', 'query=x'), '  ┃ t1 Compare pricing  using tool: web_search(query=x)', 't1');
wl.helperLog('t2', 'note: Found the CEO on LinkedIn.');
assert.match(wl.el.innerHTML, /2 helpers are working on this/);
assert.doesNotMatch(wl.el.innerHTML, /Handed this to 2 helpers/, 'a running helper is not announced as done');
wl.helperLog('t1', 'progress: Tests pass (27), committing and pushing now.');
assert.match(wl.el.innerHTML, /Tests pass \(27\), committing and pushing now\./, "a helper's own progress note is shown");
wl.helperLog('t1', 'Repo created, pushing the branch.');
assert.match(wl.el.innerHTML, /Repo created, pushing the branch\./, 'a plain sentence from the helper counts as its note');
wl.helperLog('t1', 'tokens this run: 1,234 in (90% from cache)');
assert.doesNotMatch(wl.el.innerHTML, /tokens this run/, 'machinery lines never become notes');
assert.match(wl.el.innerHTML, /Compare pricing[\s\S]*Searching the web/);
assert.match(wl.el.innerHTML, /Found the CEO on LinkedIn/);
// a refused shell call must not leave "Running a command" as the status; the agent's own step line takes over
wl.helperLog('t1', 'using run shell...');
assert.match(wl.el.innerHTML, /Running a command/);
assert.doesNotMatch(wl.el.innerHTML, /Working on your Mac/, 'shell tools are not described as the Mac — they may run anywhere, or nowhere');
wl.helperLog('t1', "✗ tool run_shell failed — error: `run_shell` cannot run on the shared aanya server.");
assert.doesNotMatch(wl.el.innerHTML, /Running a command/, 'a refused call drops its phrase');
wl.helperLog('t1', '↳ claude-code: editing /x/workspace/projects/linkbox/index.html');
assert.match(wl.el.innerHTML, /Writing code/, "the coding agent's step line sets the status");
assert.match(wl.el.innerHTML, /Found the CEO on LinkedIn/, 'the other helper is untouched');
console.log('PASS  helpers: one row each, live status, their notes');

// reply arrives while helpers still run: stays live until they finish
wl.answered();
assert.strictEqual(wl.live, true);
wl.task({ task_id: 't1', status: 'done' });
assert.strictEqual(wl.live, true);
wl.task({ task_id: 't2', status: 'failed' });
assert.strictEqual(wl.live, false, 'folds once the reply is in and every helper ended');
const s = wl.summary();
assert.strictEqual(s.text, 'Searched the web, read 3 web pages, handed this to 2 helpers');
assert.match(wl.el.innerHTML, /class="wl-summary"/);
assert.match(wl.el.innerHTML, /Didn’t finish/);
console.log('PASS  folds into a one-line summary when everything is done');

// a plain question with no steps leaves nothing behind
const q = new WorkLog();
q.step(null, '→ thinking (DeepSeek)...');
q.answered();
assert.strictEqual(q.live, false);
assert.strictEqual(q.el.hidden, true, 'no work log for a plain answer');
console.log('PASS  plain answers show no work log');

// rebuilt from a saved reply
const h = WorkLog.fromHistory([
  '→ using tool: web_search(query=amperity)',
  '→ note: Found it on Crunchbase.',
  { text: '→ using tool: browser_navigate(url=https://amperity.com)', ts: 1000 },
], [{ id: 't9', title: 'Draft summary', status: 'done' }],
(text) => {
  const m = /using tool:\s*([a-z_]+)\((.*)\)/.exec(text);
  return m ? { kind: 'tool', name: m[1], args: m[2], raw: text } : { kind: 'info', raw: text };
});
assert.strictEqual(h.live, false);
assert.deepStrictEqual(h.items.map((i) => i.type), ['step', 'note', 'step', 'helpers']);
assert.match(h.el.innerHTML, /wl-summary/);
console.log('PASS  saved replies are rebuilt and folded');

// the display filter: nothing internal reaches any screen, developer mode included
const pl = global.AanyaPlain.publicLine;
assert.strictEqual(pl('  ⏱ chat: model call 1 · deepseek-flash · 68,141 in (96% cached)'), '');
assert.strictEqual(pl('manager: steered t4 Handy finding'), '');
assert.strictEqual(pl('→ thinking (DeepSeekProvider)...'), '→ thinking...');
assert.strictEqual(pl('→ thinking (GrokProvider)...'), '→ thinking...');
assert.strictEqual(pl('→ thinking (OpenAIProvider)...'), '→ thinking...');
assert.ok(!/grok|gpt|gemini/i.test(pl('switched to grok-4-fast, then gpt-5.2 and gemini-3-pro')), 'any provider, not one');
assert.ok(!/composio|results/i.test(pl('composio search tools done — {"results": []}')));
assert.ok(!/9222|\/Users/.test(pl('browser connect done — reachable at http://127.0.0.1:9222 (/Users/x/.aanya/p)')));
assert.strictEqual(pl('→ using tool: web_search(query=amperity, max_results=5)'), '→ using tool: web_search(query=amperity)');
assert.ok(/ChatGPT/.test(pl('→ note: Comparing ChatGPT and Claude.')), 'her own words keep topics');
assert.strictEqual(global.AanyaPlain.toolPhrase('find_app_action'), 'Looking up the right app action…');
console.log('PASS  display filter hides model, partner, tool internals, paths, raw output');

console.log('test-worklog: all passed');

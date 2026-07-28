"""The single-page UI served at `/` — a phone-friendly way to talk to aanya
without building a native app.

Kept as a Python string (no static-file serving, no build step, no CDN) so the
server stays one process with zero extra deployment moving parts. The API token
is entered by the user and stored in localStorage — deliberately NOT baked into
the served HTML, so the page itself is safe to load from any device and the
token never travels except as an Authorization header.
"""

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0f1115">
<title>aanya</title>
<style>
  :root {
    --bg: #0f1115; --panel: #171a21; --line: #262b36;
    --text: #e8eaed; --dim: #9aa3b2; --accent: #7dd3a0; --danger: #ff8080;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
    display: flex; flex-direction: column; height: 100dvh;
    padding: env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left);
  }
  header {
    padding: 12px 16px; border-bottom: 1px solid var(--line);
    display: flex; align-items: center; gap: 10px; flex: 0 0 auto;
  }
  header h1 { font-size: 17px; margin: 0; font-weight: 600; letter-spacing: .2px; }
  header .sp { flex: 1; }
  button {
    font: inherit; border-radius: 8px; border: 1px solid var(--line);
    background: var(--panel); color: var(--text); padding: 9px 14px; cursor: pointer;
  }
  button.primary { background: var(--accent); color: #0b0d10; border-color: var(--accent); font-weight: 600; }
  button:disabled { opacity: .5; cursor: default; }
  #log { flex: 1 1 auto; overflow-y: auto; padding: 16px; display: flex; flex-direction: column; gap: 12px; }
  .msg { max-width: 90%; padding: 10px 13px; border-radius: 12px; white-space: pre-wrap; overflow-wrap: anywhere; }
  .me { align-self: flex-end; background: #23303f; border-bottom-right-radius: 3px; }
  .her { align-self: flex-start; background: var(--panel); border: 1px solid var(--line); border-bottom-left-radius: 3px; }
  .err { align-self: flex-start; background: #2a1b1b; border: 1px solid #4a2b2b; color: var(--danger); }
  .meta { font-size: 12px; color: var(--dim); align-self: center; }
  form { display: flex; gap: 8px; padding: 12px 16px; border-top: 1px solid var(--line); flex: 0 0 auto; }
  textarea {
    flex: 1; resize: none; font: inherit; color: var(--text); background: var(--panel);
    border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; max-height: 120px;
  }
  textarea:focus, button:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  dialog {
    background: var(--panel); color: var(--text); border: 1px solid var(--line);
    border-radius: 12px; padding: 20px; max-width: 90vw; width: 340px;
  }
  dialog::backdrop { background: rgba(0,0,0,.6); }
  dialog input {
    width: 100%; font: inherit; padding: 10px; margin: 12px 0; border-radius: 8px;
    border: 1px solid var(--line); background: var(--bg); color: var(--text);
  }
  .spin { display: inline-block; width: 12px; height: 12px; border: 2px solid var(--dim);
          border-top-color: transparent; border-radius: 50%; animation: r .8s linear infinite; }
  @keyframes r { to { transform: rotate(360deg); } }
  @media (prefers-reduced-motion: reduce) { .spin { animation: none; } }
</style>
</head>
<body>
<header>
  <h1>aanya</h1>
  <span class="sp"></span>
  <button id="tasks-btn" type="button">Tasks</button>
  <button id="key-btn" type="button">Key</button>
</header>

<div id="log"></div>

<form id="form">
  <textarea id="input" rows="1" placeholder="Ask aanya…" autocomplete="off"></textarea>
  <button class="primary" id="send" type="submit">Send</button>
</form>

<dialog id="key-dialog">
  <strong>API token</strong>
  <input id="key-input" type="password" placeholder="AANYA_API_TOKEN" autocomplete="off">
  <div style="display:flex;gap:8px;justify-content:flex-end">
    <button type="button" id="key-cancel">Cancel</button>
    <button type="button" class="primary" id="key-save">Save</button>
  </div>
</dialog>

<script>
const log = document.getElementById('log');
const form = document.getElementById('form');
const input = document.getElementById('input');
const send = document.getElementById('send');
const dlg = document.getElementById('key-dialog');
const keyInput = document.getElementById('key-input');

const tokenKey = 'aanya_token';
const getToken = () => localStorage.getItem(tokenKey) || '';

function add(text, cls) {
  const d = document.createElement('div');
  d.className = 'msg ' + cls;
  d.textContent = text;
  log.appendChild(d);
  log.scrollTop = log.scrollHeight;
  return d;
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + getToken(), ...(opts.headers || {}) },
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error || ('HTTP ' + res.status));
  return body;
}

form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const text = input.value.trim();
  if (!text) return;
  if (!getToken()) { dlg.showModal(); return; }

  add(text, 'me');
  input.value = ''; input.style.height = 'auto';
  send.disabled = true;
  const pending = add('', 'her');
  pending.innerHTML = '<span class="spin"></span>';

  try {
    const data = await api('/ask', { method: 'POST', body: JSON.stringify({ text }) });
    pending.textContent = data.answer;
  } catch (err) {
    pending.remove();
    add(err.message, 'err');
  } finally {
    send.disabled = false;
    input.focus();
  }
});

// Enter sends, Shift+Enter newlines — but only on a non-touch device, since on
// a phone keyboard Enter should insert a newline rather than fire the request.
input.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !matchMedia('(pointer: coarse)').matches) {
    e.preventDefault();
    form.requestSubmit();
  }
});
input.addEventListener('input', () => {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 120) + 'px';
});

document.getElementById('tasks-btn').addEventListener('click', async () => {
  if (!getToken()) { dlg.showModal(); return; }
  try {
    const { tasks } = await api('/tasks');
    if (!tasks.length) { add('No background tasks.', 'meta'); return; }
    const lines = tasks.map(t => {
      const bits = [t.id + ' · ' + t.status + ' · ' + t.title];
      if (t.result) bits.push('  ' + t.result);
      if (t.error) bits.push('  error: ' + t.error);
      return bits.join('\\n');
    });
    add(lines.join('\\n\\n'), 'her');
  } catch (err) { add(err.message, 'err'); }
});

document.getElementById('key-btn').addEventListener('click', () => {
  keyInput.value = getToken();
  dlg.showModal();
});
document.getElementById('key-cancel').addEventListener('click', () => dlg.close());
document.getElementById('key-save').addEventListener('click', () => {
  localStorage.setItem(tokenKey, keyInput.value.trim());
  dlg.close();
  input.focus();
});

if (!getToken()) dlg.showModal();
</script>
</body>
</html>
"""

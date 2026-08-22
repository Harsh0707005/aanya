// CommonJS mirror of src/lib/chat.ts helpers needed by hermetic Node tests.
// Keep in sync with stripDispatchAck / hydrateExchangeToMessages / the
// background_pending / answer / error reducer cases. Deliberately not a
// full port of chat.ts.

'use strict';

const { stripAttachedFileBlocks } = require('./markdown');

const BACKGROUND_PENDING_TEXT = 'processing in background — this can take a while';
const BACKGROUND_STILL_WAITING_TEXT = 'still processing — check back in a moment';

const START_TASK_ECHO_RE =
  /Started background task (t\d+)\s*:\s*"([^"]*)"\s*\.?\s*It is running now in the background\s*[.—\-–]*/i;
const START_TASK_INSTRUCTION_RE =
  /Tell the user briefly that you've started it;\s*do NOT report a result yet\s*[—\-–-]\s*you'll be notified when it finishes\s*\.?/gi;
const DO_NOT_DISPATCH_AGAIN_RE = /Do NOT dispatch this work again\s*\.?/gi;

function stripDispatchAck(text) {
  let clean = text || '';
  let ack = null;
  const m = START_TASK_ECHO_RE.exec(clean);
  if (m) {
    ack = `started background task ${m[1]} — ${m[2]}`;
    clean = clean.replace(START_TASK_ECHO_RE, '');
  }
  clean = clean.replace(START_TASK_INSTRUCTION_RE, '');
  clean = clean.replace(DO_NOT_DISPATCH_AGAIN_RE, '');
  clean = clean.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  return { clean, ack };
}

function friendlyDispatchPlaceholder(ack) {
  const rest = ack.startsWith('started background task ')
    ? ack.slice('started background task '.length)
    : ack;
  return `Started background task ${rest} (running in the background).`;
}

function emptyThoughts() {
  return { steps: [], startedAt: Date.now(), live: true, taskIds: [], seenActivity: [] };
}

function appendStep(thoughts, text) {
  const raw = String(text || '').trim();
  if (!raw) return thoughts;
  return {
    ...thoughts,
    steps: [...thoughts.steps, { kind: 'info', raw, icon: '\u00b7', name: '', args: '', output: '', status: '' }],
    live: true,
  };
}

function hydrateExchangeToMessages(raw, index) {
  const out = [];
  if (raw.query) {
    out.push({
      id: `hist-u-${index}`,
      role: 'user',
      text: stripAttachedFileBlocks(raw.query),
      attachments: raw.user_attachments,
    });
  }

  let thoughts = emptyThoughts();
  thoughts = { ...thoughts, live: false };
  const taskStatuses = {};

  (raw.activity || []).forEach((a) => {
    const text = typeof a === 'string' ? a : (a && a.text) || '';
    if (text) thoughts = appendStep(thoughts, text);
  });

  (raw.tasks || []).forEach((t) => {
    const id = t.task_id != null ? String(t.task_id) : (t.id != null ? String(t.id) : '');
    if (!id) return;
    if (!thoughts.taskIds.includes(id)) thoughts = { ...thoughts, taskIds: [...thoughts.taskIds, id] };
    taskStatuses[id] = t.status || 'done';
  });

  const rawResponse = raw.response || '';
  const stripped = stripDispatchAck(rawResponse);
  let text;
  if (raw.outcome) {
    text = stripAttachedFileBlocks(raw.outcome);
    if (stripped.ack) thoughts = appendStep(thoughts, stripped.ack);
  } else if (stripped.ack) {
    const clean = stripAttachedFileBlocks(stripped.clean);
    text = clean || friendlyDispatchPlaceholder(stripped.ack);
    thoughts = appendStep(thoughts, stripped.ack);
  } else {
    text = stripAttachedFileBlocks(rawResponse);
  }

  out.push({
    id: `hist-a-${index}`,
    role: 'aanya',
    text,
    thoughts: (thoughts.steps.length || thoughts.taskIds.length) ? thoughts : undefined,
    taskStatuses,
    attachments: raw.attachments,
  });
  return out;
}

function chatReducer(messages, action) {
  switch (action.type) {
    case 'add_pending_aanya':
      return [...messages, {
        id: action.id, role: 'aanya', text: '', pending: true,
        thoughts: emptyThoughts(), taskStatuses: {},
      }];

    case 'background_pending': {
      const idx = messages.findIndex((m) => m.id === action.id);
      if (idx < 0) return messages;
      const next = messages.slice();
      next[idx] = {
        ...next[idx],
        pending: true,
        background: true,
        text: action.text || BACKGROUND_PENDING_TEXT,
        role: 'aanya',
      };
      return next;
    }

    case 'answer': {
      const idx = messages.findIndex((m) => m.id === action.id);
      if (idx < 0) return messages;
      const msg = messages[idx];
      const next = messages.slice();
      const stripped = stripDispatchAck(action.text);
      let text = action.text;
      let thoughts = msg.thoughts;
      if (stripped.ack) {
        text = stripped.clean.trim()
          ? stripped.clean
          : friendlyDispatchPlaceholder(stripped.ack);
        thoughts = appendStep(thoughts || emptyThoughts(), stripped.ack);
      }
      next[idx] = {
        ...msg,
        text,
        pending: false,
        background: false,
        attachments: action.attachments ?? msg.attachments,
        thoughts,
      };
      return next;
    }

    case 'error': {
      const idx = messages.findIndex((m) => m.id === action.id);
      if (idx < 0) return [...messages, { id: action.id, role: 'error', text: action.text }];
      const next = messages.slice();
      next[idx] = {
        ...next[idx],
        role: 'error',
        text: action.text,
        pending: false,
        background: false,
        thoughts: undefined,
      };
      return next;
    }

    default:
      return messages;
  }
}

module.exports = {
  chatReducer,
  stripDispatchAck,
  hydrateExchangeToMessages,
  BACKGROUND_PENDING_TEXT,
  BACKGROUND_STILL_WAITING_TEXT,
};

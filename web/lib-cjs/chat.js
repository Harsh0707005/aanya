// CommonJS mirror of src/lib/chat.ts helpers needed by hermetic Node tests.
// Keep in sync with stripDispatchAck / hydrateExchangeToMessages / the
// background_pending / answer / error / task_event reducer cases.

'use strict';

const { stripAttachedFileBlocks } = require('./markdown');

const BACKGROUND_PENDING_TEXT = 'processing in background — this can take a while';
const BACKGROUND_STILL_WAITING_TEXT = 'still processing — check back in a moment';
const TERMINAL_TASK = new Set(['done', 'failed', 'cancelled']);

const START_TASK_ECHO_RE =
  /Started background task (t\d+)\s*:\s*"([^"]*)"\s*\.?\s*It is running now in the background\s*[.—\-–]*/i;
const START_TASK_INSTRUCTION_RE =
  /Tell the user briefly that you've started it;\s*do NOT report a result yet\s*[—\-–-]\s*you'll be notified when it finishes\s*\.?/gi;
const DO_NOT_DISPATCH_AGAIN_RE = /Do NOT dispatch this work again\s*\.?/gi;

function stripDispatchAck(text) {
  let clean = text || '';
  let ack = null;
  let taskId = null;
  const m = START_TASK_ECHO_RE.exec(clean);
  if (m) {
    taskId = m[1];
    ack = `started background task ${m[1]} — ${m[2]}`;
    clean = clean.replace(START_TASK_ECHO_RE, '');
  }
  clean = clean.replace(START_TASK_INSTRUCTION_RE, '');
  clean = clean.replace(DO_NOT_DISPATCH_AGAIN_RE, '');
  clean = clean.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  return { clean, ack, taskId };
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

function appendStep(thoughts, text, taskId) {
  const raw = String(text || '').trim();
  if (!raw) return thoughts;
  const taskIds = taskId && !thoughts.taskIds.includes(taskId)
    ? [...thoughts.taskIds, taskId]
    : thoughts.taskIds;
  return {
    ...thoughts,
    steps: [...thoughts.steps, {
      kind: 'info', raw, icon: '\u00b7', name: '', args: '', output: '',
      status: '', taskId: taskId || null,
    }],
    taskIds,
    live: true,
  };
}

function hydrateExchangeToMessages(raw, index) {
  const out = [];
  const createdAt = raw.created_at || undefined;
  if (raw.query) {
    out.push({
      id: `hist-u-${index}`,
      role: 'user',
      text: stripAttachedFileBlocks(raw.query),
      attachments: raw.user_attachments,
      createdAt,
    });
  }

  let thoughts = emptyThoughts();
  thoughts = { ...thoughts, live: false };
  const taskStatuses = {};

  (raw.activity || []).forEach((a) => {
    const text = typeof a === 'string' ? a : (a && a.text) || '';
    const tid = (a && typeof a === 'object') ? (a.task_id || a.taskId || null) : null;
    if (text) thoughts = appendStep(thoughts, text, tid);
  });

  (raw.tasks || []).forEach((t) => {
    const id = t.task_id != null ? String(t.task_id) : (t.id != null ? String(t.id) : '');
    if (!id) return;
    if (!thoughts.taskIds.includes(id)) thoughts = { ...thoughts, taskIds: [...thoughts.taskIds, id] };
    taskStatuses[id] = t.status || 'done';
    const seen = new Set(thoughts.seenActivity || []);
    const lines = [];
    (t.recent_activity || []).forEach((a) => { if (a && a.message) lines.push(a.message); });
    (t.activity || []).forEach((a) => {
      const text = typeof a === 'string' ? a : (a && (a.text || a.message)) || '';
      if (text) lines.push(text);
    });
    lines.forEach((line) => {
      const key = String(line).trim();
      if (!key || seen.has(key)) return;
      seen.add(key);
      thoughts = appendStep(thoughts, line, id);
    });
    thoughts = { ...thoughts, seenActivity: [...seen] };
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
  if (stripped.taskId && !thoughts.taskIds.includes(stripped.taskId)) {
    thoughts = { ...thoughts, taskIds: [...thoughts.taskIds, stripped.taskId] };
  }

  out.push({
    id: `hist-a-${index}`,
    role: 'aanya',
    text,
    createdAt,
    thoughts: (thoughts.steps.length || thoughts.taskIds.length) ? thoughts : undefined,
    taskStatuses,
    attachments: raw.attachments,
  });
  return out;
}

function findMessageIndexForTask(messages, taskId) {
  if (!taskId) return -1;
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].thoughts && messages[i].thoughts.taskIds.includes(taskId)) return i;
  }
  return -1;
}

function lastBackgroundAckIndex(messages) {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.role !== 'aanya' || !m.thoughts) continue;
    if (m.thoughts.taskIds.length) return i;
  }
  return -1;
}

function resolveTargetIndex(messages, taskId) {
  const byTask = findMessageIndexForTask(messages, taskId);
  if (byTask >= 0) return byTask;
  const ack = lastBackgroundAckIndex(messages);
  if (ack >= 0) return ack;
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].role === 'aanya' && messages[i].thoughts && messages[i].thoughts.live) return i;
  }
  return -1;
}

function chatReducer(messages, action) {
  switch (action.type) {
    case 'add_user':
      return [...messages, {
        id: action.id, role: 'user', text: action.text,
        attachments: action.attachments,
        createdAt: new Date().toISOString(),
      }];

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
      const taskStatuses = { ...(msg.taskStatuses || {}) };
      if (stripped.ack) {
        text = stripped.clean.trim()
          ? stripped.clean
          : friendlyDispatchPlaceholder(stripped.ack);
        thoughts = appendStep(thoughts || emptyThoughts(), stripped.ack);
        if (stripped.taskId) {
          const ids = thoughts.taskIds.includes(stripped.taskId)
            ? thoughts.taskIds
            : [...thoughts.taskIds, stripped.taskId];
          thoughts = { ...thoughts, taskIds: ids, expectingTask: true, live: true };
          if (!taskStatuses[stripped.taskId]) taskStatuses[stripped.taskId] = 'running';
        }
      }
      next[idx] = {
        ...msg,
        text,
        pending: false,
        background: false,
        attachments: action.attachments ?? msg.attachments,
        thoughts,
        taskStatuses,
      };
      return next;
    }

    case 'task_event': {
      const taskId = String(action.event.task_id ?? action.event.id ?? '');
      if (!taskId) return messages;
      const idx = resolveTargetIndex(messages, taskId);
      if (idx < 0) return messages;
      const msg = messages[idx];
      let thoughts = msg.thoughts || emptyThoughts();
      if (!thoughts.taskIds.includes(taskId)) {
        thoughts = { ...thoughts, taskIds: [...thoughts.taskIds, taskId] };
      }
      const rawStatus = action.event.status;
      const displayStatus = (rawStatus === 'started' || rawStatus === 'slow'
        || rawStatus === 'reviewing' || rawStatus === 'tool_failed')
        ? 'running'
        : (rawStatus || 'running');
      const taskStatuses = { ...(msg.taskStatuses || {}), [taskId]: displayStatus };
      let text = msg.text;
      if (rawStatus === 'done' && action.event.result) text = action.event.result;
      else if (rawStatus === 'failed' && action.event.error) text = `Task failed: ${action.event.error}`;
      if (TERMINAL_TASK.has(displayStatus)) {
        thoughts = { ...thoughts, live: false };
      }
      const next = messages.slice();
      next[idx] = {
        ...msg, thoughts, taskStatuses, text,
        pending: false,
        background: TERMINAL_TASK.has(displayStatus) ? false : msg.background,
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

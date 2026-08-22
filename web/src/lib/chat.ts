// Chat message state machine — a React-friendly reducer replacing app.js's
// DOM-attached `el._thoughts` object and the free functions that mutated it
// (appendThoughtStep/handleTaskEvent/applyTaskOutcome/collapseThoughts/etc,
// client/app.js lines ~1242-1780). Same behavior, expressed as pure
// (state, action) => state transitions instead of DOM mutation.

import { looksLikeBackgroundAck, parseActivityStep } from './activity';
import { stripAttachedFileBlocks } from './markdown';
import type { ChatMessage, ChatThoughts, RawMessage, TaskEventLike, TaskStatus } from './types';

const TERMINAL_TASK = new Set(['done', 'failed', 'cancelled']);

const START_TASK_ECHO_RE =
  /Started background task (t\d+)\s*:\s*"([^"]*)"\s*\.?\s*It is running now in the background\s*[.—\-–]*/i;
const START_TASK_INSTRUCTION_RE =
  /Tell the user briefly that you've started it;\s*do NOT report a result yet\s*[—\-–-]\s*you'll be notified when it finishes\s*\.?/gi;
const DO_NOT_DISPATCH_AGAIN_RE = /Do NOT dispatch this work again\s*\.?/gi;

/** Strip raw start_task tool echo + internal instruction from bubble text.
 *  Returns cleaned text, a thoughts-panel ack line, and the parsed task id
 *  when an echo was found — pinning the id early is what lets a later WS
 *  `done` event land on this bubble instead of a newer live turn. */
export function stripDispatchAck(text: string): { clean: string; ack: string | null; taskId: string | null } {
  let clean = text || '';
  let ack: string | null = null;
  let taskId: string | null = null;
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

function friendlyDispatchPlaceholder(ack: string): string {
  // ack: "started background task <id> — <title>"
  const rest = ack.startsWith('started background task ')
    ? ack.slice('started background task '.length)
    : ack;
  return `Started background task ${rest} (running in the background).`;
}

export function newId(prefix = 'm'): string {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
}

function emptyThoughts(): ChatThoughts {
  return { steps: [], startedAt: Date.now(), live: true, taskIds: [], seenActivity: [] };
}

function normalizeTaskId(id: unknown): string {
  if (id == null || id === '') return '';
  return String(id);
}

// ---------------------------------------------------------------------
// Message lookup — mirrors findMessageForTask / liveTurnMessage /
// lastBackgroundAckMessage, but over the plain messages array instead of
// live DOM + module-level anchor variables.
// ---------------------------------------------------------------------

export function findMessageIndexForTask(messages: ChatMessage[], taskId: string): number {
  if (!taskId) return -1;
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].thoughts?.taskIds.includes(taskId)) return i;
  }
  return -1;
}

export function liveTurnIndex(messages: ChatMessage[]): number {
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].role === 'aanya' && messages[i].thoughts?.live) return i;
  }
  return -1;
}

export function lastBackgroundAckIndex(messages: ChatMessage[]): number {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (m.role !== 'aanya' || !m.thoughts) continue;
    if (m.thoughts.taskIds.length || looksLikeBackgroundAck(m.text)) return i;
  }
  return -1;
}

function resolveTargetIndex(messages: ChatMessage[], taskId: string): number {
  // Prefer an already-pinned chip, then the manager's "started…" ack bubble,
  // and only then the newest live turn — a newer follow-up while a worker
  // runs must not steal the completion.
  const byTask = findMessageIndexForTask(messages, taskId);
  if (byTask >= 0) return byTask;
  const ack = lastBackgroundAckIndex(messages);
  if (ack >= 0) return ack;
  return liveTurnIndex(messages);
}

// ---------------------------------------------------------------------
// Pure per-message updates
// ---------------------------------------------------------------------

function appendStep(thoughts: ChatThoughts, text: string, taskId?: string | null): ChatThoughts {
  const step = parseActivityStep(text, taskId);
  if (!step.raw?.trim()) return thoughts;

  // Patch a running tool step in place on its matching done/fail event,
  // rather than appending a duplicate row (mirrors patchRunningToolStep).
  if (step.kind === 'tool-done' || step.kind === 'tool-fail') {
    const idx = [...thoughts.steps].reverse().findIndex((s) => (
      (s.kind === 'tool' || s.kind === 'tool-done' || s.kind === 'tool-fail')
      && s.name === step.name
      && s.status !== 'done' && s.status !== 'failed'
      && (!step.taskId || !s.taskId || s.taskId === step.taskId)
    ));
    if (idx >= 0) {
      const realIdx = thoughts.steps.length - 1 - idx;
      const steps = thoughts.steps.slice();
      steps[realIdx] = {
        ...steps[realIdx],
        status: step.kind === 'tool-fail' ? 'failed' : 'done',
        kind: step.kind,
        icon: step.icon,
      };
      return { ...thoughts, steps };
    }
  }

  const taskIds = step.taskId && !thoughts.taskIds.includes(step.taskId)
    ? [...thoughts.taskIds, step.taskId]
    : thoughts.taskIds;
  const expectingTask = step.name === 'start_task' ? true : thoughts.expectingTask;
  return { ...thoughts, steps: [...thoughts.steps, step], taskIds, expectingTask, live: true };
}

function tasksStillRunning(thoughts: ChatThoughts | undefined, statuses: Record<string, TaskStatus> | undefined): boolean {
  if (!thoughts) return false;
  return thoughts.taskIds.some((id) => {
    const status = statuses?.[id];
    return !status || !TERMINAL_TASK.has(status);
  });
}

function collapse(thoughts: ChatThoughts): ChatThoughts {
  return { ...thoughts, live: false };
}

// ---------------------------------------------------------------------
// Conversation-history hydration — one RawMessage (a logged exchange) turns
// into a user ChatMessage + an aanya ChatMessage. Mirrors
// hydrateAanyaMessage, minus DOM: activity/steps replay into thoughts,
// tasks replay into taskIds/taskStatuses, then the outcome text resolves
// the bubble. `speak` is never set true for history — only a live answer
// speaks (see useAskStream's caller).
// ---------------------------------------------------------------------

export function hydrateExchangeToMessages(raw: RawMessage, index: number): ChatMessage[] {
  const out: ChatMessage[] = [];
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
  const taskStatuses: Record<string, TaskStatus> = {};

  const activity = raw.activity || [];
  if (activity.length) {
    activity.forEach((a) => {
      const text = typeof a === 'string' ? a : (a && a.text) || '';
      const taskId = (a && typeof a === 'object') ? (a.task_id || a.taskId || null) : null;
      if (text) thoughts = appendStep(thoughts, text, taskId);
    });
  } else if (raw.steps && raw.steps.length) {
    thoughts = { ...thoughts, steps: raw.steps.map((s) => ({
      kind: s.kind || 'info', name: s.name || '', args: s.args || '', output: s.output || '',
      icon: s.icon || '\u00b7', raw: s.raw || s.args || s.name || '', taskId: s.taskId || s.task_id || null,
      status: s.status || '',
    })) };
  }

  (raw.tasks || []).forEach((t) => {
    const id = normalizeTaskId(t.task_id ?? t.id);
    if (!id) return;
    if (!thoughts.taskIds.includes(id)) thoughts = { ...thoughts, taskIds: [...thoughts.taskIds, id] };
    taskStatuses[id] = (t.status || 'done') as TaskStatus;
    const seen = new Set(thoughts.seenActivity || []);
    const lines: string[] = [];
    (t.recent_activity || []).forEach((a) => { if (a?.message) lines.push(a.message); });
    (t.activity || []).forEach((a) => {
      const text = typeof a === 'string' ? a : (a as { text?: string; message?: string })?.text
        || (a as { message?: string })?.message || '';
      if (text) lines.push(text);
    });
    lines.forEach((line) => {
      const key = line.trim();
      if (!key || seen.has(key)) return;
      seen.add(key);
      thoughts = appendStep(thoughts, line, id);
    });
    thoughts = { ...thoughts, seenActivity: [...seen] };
  });

  const running = tasksStillRunning(thoughts, taskStatuses);
  thoughts = { ...thoughts, live: running };

  const rawResponse = raw.response || '';
  const stripped = stripDispatchAck(rawResponse);
  let text: string;
  if (raw.outcome) {
    text = stripAttachedFileBlocks(raw.outcome);
    if (stripped.ack) {
      thoughts = appendStep(thoughts, stripped.ack);
    }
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

export function hydrateHistory(rows: RawMessage[]): ChatMessage[] {
  return rows.flatMap((raw, idx) => hydrateExchangeToMessages(raw, idx));
}

// ---------------------------------------------------------------------
// Reducer
// ---------------------------------------------------------------------

export type ChatAction =
  | { type: 'add_user'; id: string; text: string; attachments?: ChatMessage['attachments'] }
  | { type: 'add_pending_aanya'; id: string }
  | { type: 'background_pending'; id: string; text?: string }
  | { type: 'activity'; text: string; taskId?: string | null }
  | { type: 'task_event'; event: TaskEventLike }
  | { type: 'answer'; id: string; text: string; attachments?: ChatMessage['attachments']; speak?: boolean }
  | { type: 'error'; id: string; text: string }
  | { type: 'ingest_task_snapshot'; task: TaskEventLike }
  | { type: 'hydrate'; messages: ChatMessage[] }
  | { type: 'clear' };

export const BACKGROUND_PENDING_TEXT = 'processing in background — this can take a while';
export const BACKGROUND_STILL_WAITING_TEXT = 'still processing — check back in a moment';

export interface ChatSideEffect {
  speak?: string;
}

export function chatReducer(
  messages: ChatMessage[],
  action: ChatAction,
  onSideEffect?: (effect: ChatSideEffect) => void,
): ChatMessage[] {
  switch (action.type) {
    case 'add_user':
      return [...messages, {
        id: action.id,
        role: 'user',
        text: action.text,
        attachments: action.attachments,
        createdAt: new Date().toISOString(),
      }];

    case 'add_pending_aanya':
      return [...messages, {
        id: action.id, role: 'aanya', text: '', pending: true, thoughts: emptyThoughts(), taskStatuses: {},
      }];

    case 'background_pending': {
      // SSE aborted (network / iOS suspend) before an answer arrived — keep
      // the pending bubble, mark it as background work, never flip to error.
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

    case 'activity': {
      let idx = -1;
      if (action.taskId) idx = findMessageIndexForTask(messages, action.taskId);
      if (idx < 0) idx = liveTurnIndex(messages) >= 0 ? liveTurnIndex(messages) : lastBackgroundAckIndex(messages);
      if (idx < 0) idx = messages.length - 1;
      if (idx < 0 || !messages[idx].thoughts) return messages;
      const next = messages.slice();
      next[idx] = { ...next[idx], thoughts: appendStep(next[idx].thoughts!, action.text, action.taskId) };
      return next;
    }

    case 'task_event': {
      const taskId = normalizeTaskId(action.event.task_id ?? action.event.id);
      if (!taskId) return messages;
      const idx = resolveTargetIndex(messages, taskId);
      if (idx < 0) return messages;
      const msg = messages[idx];
      let thoughts = msg.thoughts || emptyThoughts();
      if (!thoughts.taskIds.includes(taskId)) thoughts = { ...thoughts, taskIds: [...thoughts.taskIds, taskId] };
      thoughts = { ...thoughts, live: true };

      // Snapshot / rich task payloads can carry recent_activity — ingest so
      // reconnect backfill and drawer refresh populate thoughts live.
      const seen = new Set(thoughts.seenActivity || []);
      const lines: string[] = [];
      (action.event.recent_activity || []).forEach((a) => { if (a?.message) lines.push(a.message); });
      (action.event.activity || []).forEach((a) => {
        const text = typeof a === 'string' ? a : (a as { text?: string; message?: string })?.text
          || (a as { message?: string })?.message || '';
        if (text) lines.push(text);
      });
      if (action.event.current_step) lines.push(action.event.current_step);
      lines.forEach((line) => {
        const key = line.trim();
        if (!key || seen.has(key)) return;
        seen.add(key);
        thoughts = appendStep(thoughts, line, taskId);
      });
      thoughts = { ...thoughts, seenActivity: [...seen] };

      const rawStatus = action.event.status;
      const displayStatus: TaskStatus = (rawStatus === 'started' || rawStatus === 'slow' || rawStatus === 'reviewing' || rawStatus === 'tool_failed')
        ? 'running'
        : (rawStatus || 'running');
      const taskStatuses = { ...(msg.taskStatuses || {}), [taskId]: displayStatus };

      let text = msg.text;
      if (rawStatus === 'done' && action.event.result) {
        text = action.event.result;
        onSideEffect?.({ speak: text });
      } else if (rawStatus === 'failed' && action.event.error) {
        text = `Task failed: ${action.event.error}`;
      } else if (rawStatus === 'cancelled' && action.event.result) {
        text = action.event.result;
      }

      if (TERMINAL_TASK.has(displayStatus) && !tasksStillRunning(thoughts, taskStatuses)) {
        thoughts = collapse(thoughts);
      }

      const next = messages.slice();
      next[idx] = {
        ...msg,
        thoughts,
        taskStatuses,
        text,
        pending: false,
        background: TERMINAL_TASK.has(displayStatus) ? false : msg.background,
      };
      return next;
    }

    case 'ingest_task_snapshot': {
      const taskId = normalizeTaskId(action.task.task_id ?? action.task.id);
      if (!taskId) return messages;
      const idx = findMessageIndexForTask(messages, taskId);
      if (idx < 0) return messages;
      const msg = messages[idx];
      let thoughts = msg.thoughts || emptyThoughts();
      const seen = new Set(thoughts.seenActivity || []);
      const lines: string[] = [];
      (action.task.recent_activity || []).forEach((a) => { if (a?.message) lines.push(a.message); });
      (action.task.activity || []).forEach((a) => {
        const text = typeof a === 'string' ? a : (a as { text?: string; message?: string })?.text
          || (a as { message?: string })?.message || '';
        if (text) lines.push(text);
      });
      lines.forEach((line) => {
        const key = line.trim();
        if (!key || seen.has(key)) return;
        seen.add(key);
        thoughts = appendStep(thoughts, line, taskId);
      });
      thoughts = { ...thoughts, seenActivity: [...seen] };

      const taskStatuses = { ...(msg.taskStatuses || {}), [taskId]: (action.task.status || 'running') as TaskStatus };
      let text = msg.text;
      if (action.task.status === 'done' && action.task.result) text = action.task.result;
      else if (action.task.status === 'failed' && action.task.error) text = `Task failed: ${action.task.error}`;

      if (TERMINAL_TASK.has(action.task.status || '') && !tasksStillRunning(thoughts, taskStatuses)) {
        thoughts = collapse(thoughts);
      }

      const next = messages.slice();
      next[idx] = { ...msg, thoughts, taskStatuses, text, pending: false };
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
        if (stripped.taskId) {
          const ids = thoughts.taskIds.includes(stripped.taskId)
            ? thoughts.taskIds
            : [...thoughts.taskIds, stripped.taskId];
          thoughts = { ...thoughts, taskIds: ids, expectingTask: true, live: true };
        }
      }
      const taskStatuses = { ...(msg.taskStatuses || {}) };
      if (stripped.taskId && !taskStatuses[stripped.taskId]) {
        taskStatuses[stripped.taskId] = 'running';
      }
      const keepLive = thoughts && (
        thoughts.taskIds.length > 0
        || thoughts.expectingTask
        || looksLikeBackgroundAck(text)
      );
      next[idx] = {
        ...msg,
        text,
        pending: false,
        background: false,
        attachments: action.attachments ?? msg.attachments,
        taskStatuses,
        thoughts: thoughts ? (keepLive ? thoughts : collapse(thoughts)) : thoughts,
      };
      if (action.speak && text.trim()) onSideEffect?.({ speak: text });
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

    case 'hydrate':
      return action.messages;

    case 'clear':
      return [];

    default:
      return messages;
  }
}

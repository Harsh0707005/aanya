'use strict';

/**
 * Spoken background-task announcements for the Electron voice engine.
 *
 * Phrasing mirrors orchestrator/manager.py format_announcement() — same
 * sentences for done / failed / cancelled / slow / reviewing / tool_failed.
 * The Python module is the source of the wording; this file does not invent
 * a second phrasing. Speech cleanup (markdown, JSON, paths, identifiers)
 * happens here so a fallback announcement is speakable. The short spoken
 * form comes from the brain. This file does not shorten a full answer to
 * fit a character budget.
 *
 * No Electron, no network. The voice engine owns when to speak.
 */

const TERMINAL = new Set([
  'done', 'failed', 'cancelled', 'canceled', 'error', 'interrupted',
]);

const OPENING = new Set([
  'started', 'queued', 'running', 'slow', 'reviewing', 'tool_failed',
]);

function isTerminalStatus(status) {
  return TERMINAL.has(String(status || '').toLowerCase());
}

function announcementKind(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'canceled') return 'cancelled';
  if (s === 'error') return 'failed';
  return s;
}

/**
 * Mirror of orchestrator/manager.py:format_announcement.
 * `task` is the /ws task event (title, result, error, detail) plus the
 * optional review fields the Python function reads when they are present.
 * Returns null for kinds the Python function does not phrase.
 */
function formatAnnouncement(kind, task) {
  const t = task && typeof task === 'object' ? task : {};
  const title = t.title || '';
  const detail = t.detail || '';
  if (kind === 'reviewing') {
    return `Now reviewing the work on ${title}.`;
  }
  if (kind === 'tool_failed') {
    const what = detail ? String(detail).replace(/_/g, ' ') : 'something';
    return `Quick note on ${title} — ${what} didn't work, trying a different approach.`;
  }
  if (kind === 'done') {
    let msg = `Your task, ${title}, is done.`;
    if (t.result) msg += ` ${t.result}`;
    if (t.rechecked) {
      msg += ' I double-checked this one after a review flag.';
    } else if (t.review && t.review[0] === 'concerns') {
      const note = t.review.length > 2 ? t.review[2] : '';
      if (note) msg += ` One caveat though — ${note}`;
    }
    return msg;
  }
  if (kind === 'failed') {
    let msg = `Heads up — the task ${title} ran into a problem.`;
    if (t.error) msg += ` ${t.error}`;
    return msg;
  }
  if (kind === 'slow') {
    return `Just so you know, ${title} is still running — it's taking a while.`;
  }
  if (kind === 'cancelled') {
    return `Okay, I've cancelled ${title}.`;
  }
  return null;
}

function collectStrings(value, out) {
  if (typeof value === 'string') {
    const s = value.trim();
    if (s) out.push(s);
    return;
  }
  if (typeof value === 'number' && Number.isFinite(value)) {
    out.push(String(value));
    return;
  }
  if (Array.isArray(value)) {
    for (const item of value) collectStrings(item, out);
    return;
  }
  if (value && typeof value === 'object') {
    for (const v of Object.values(value)) collectStrings(v, out);
  }
}

function flattenJsonBlob(blob) {
  try {
    const value = JSON.parse(blob);
    const parts = [];
    collectStrings(value, parts);
    return parts.join('. ');
  } catch {
    return null;
  }
}

/**
 * Full answer, cleaned for speech. Does not shorten to a tease — the notch
 * does that separately. Drops markdown syntax, file paths, UUIDs / long
 * hex, and raw JSON (string values inside a JSON blob are kept as words).
 */
function cleanForSpeech(text) {
  let s = String(text == null ? '' : text);
  if (!s.trim()) return '';
  s = s.replace(/```[\s\S]*?```/g, ' ');
  s = s.replace(/`([^`]*)`/g, '$1');
  s = s.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1');
  s = s.replace(/^#{1,6}\s+/gm, '');
  s = s.replace(/[*_~>]+/g, ' ');
  s = s.replace(/\|/g, ' ');

  const whole = s.trim();
  if ((whole.startsWith('{') && whole.endsWith('}')) || (whole.startsWith('[') && whole.endsWith(']'))) {
    const flat = flattenJsonBlob(whole);
    if (flat != null) s = flat;
  } else {
    s = s.replace(/(\{(?:[^{}]|\{[^{}]*\})*\}|\[(?:[^\[\]]|\[[^\[\]]*\])*\])/g, (blob) => {
      const flat = flattenJsonBlob(blob);
      return flat == null ? ' ' : (flat ? ` ${flat} ` : ' ');
    });
  }

  s = s.replace(/(?:^|\s)(?:\/(?:Users|opt|tmp|var|home|private|Applications|Volumes)\/\S+|~\/\S+|[A-Za-z]:\\[^\s]+)/g, ' ');
  s = s.replace(/\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi, ' ');
  s = s.replace(/\b[0-9a-f]{24,}\b/gi, ' ');
  s = s.replace(/\bt\d+\b/g, ' ');
  s = s.replace(/\s+/g, ' ').trim();
  return s;
}

/**
 * What to hand to TTS for an immediate reply.
 * `spoken` wins when the brain produced one. Otherwise the full answer,
 * cleaned, with no length cap.
 */
function speechForAnswer(full, spoken) {
  const short = typeof spoken === 'string' ? spoken.trim() : '';
  if (short) return short;
  return cleanForSpeech(full);
}

function allTerminal(turn) {
  if (!turn || !turn.tasks || turn.tasks.size === 0) return false;
  for (const task of turn.tasks.values()) {
    if (!isTerminalStatus(task.status)) return false;
  }
  return true;
}

/**
 * One spoken summary once every tracked task is terminal.
 * Empty string when there is nothing speakable (caller should notice).
 */
function consolidatedSpeech(tasks) {
  const list = [];
  if (tasks && typeof tasks.values === 'function') {
    for (const t of tasks.values()) list.push(t);
  } else if (Array.isArray(tasks)) {
    for (const t of tasks) list.push(t);
  }
  if (!list.length) return '';
  if (!list.every((t) => isTerminalStatus(t.status))) return '';
  const parts = [];
  for (const t of list) {
    const line = formatAnnouncement(announcementKind(t.status), t);
    if (line) parts.push(line);
  }
  return cleanForSpeech(parts.join(' '));
}

/**
 * Tracks the background tasks that belong to voice turns and decides when
 * a single consolidated completion may be spoken.
 *
 * A completion is queued only after the acknowledgment has been queued
 * (so a fast worker cannot upstage "On it") and only when real tasks were
 * seen. A synchronous answer never produces a completion.
 */
function createTurnBook() {
  const turns = [];
  let seq = 0;

  function open(conversationId, epoch) {
    for (const t of turns) {
      if (!t.intakeClosed) t.intakeClosed = true;
    }
    const turn = {
      id: ++seq,
      epoch: epoch || 0,
      conversationId: conversationId ? String(conversationId) : null,
      tasks: new Map(),
      intakeClosed: false,
      streamClosed: false,
      ackQueued: false,
      sawTask: false,
      wantWorking: false,
      completionQueued: false,
      slowQueued: new Set(),
    };
    turns.push(turn);
    return turn;
  }

  function apply(turn, ev) {
    const id = String(ev.task_id);
    const prev = turn.tasks.get(id) || {};
    const status = ev.status != null && ev.status !== '' ? String(ev.status) : (prev.status || '');
    const next = {
      ...prev,
      task_id: id,
      status,
      title: ev.title != null && String(ev.title) !== '' ? String(ev.title) : (prev.title || ''),
      result: ev.result != null ? ev.result : prev.result,
      error: ev.error != null ? ev.error : prev.error,
      detail: ev.detail != null ? ev.detail : (prev.detail || ''),
      conversation_id: ev.conversation_id || prev.conversation_id || turn.conversationId,
      rechecked: ev.rechecked != null ? ev.rechecked : prev.rechecked,
      review: ev.review || prev.review,
    };
    turn.tasks.set(id, next);
    turn.sawTask = true;
    return next;
  }

  function decide(turn) {
    if (allTerminal(turn) && turn.ackQueued && turn.sawTask && !turn.completionQueued) {
      turn.completionQueued = true;
      return { action: 'complete', turn, text: consolidatedSpeech(turn.tasks) };
    }
    if (turn.sawTask && !allTerminal(turn)) {
      turn.wantWorking = true;
      return { action: 'working', turn };
    }
    return { action: 'tracked', turn };
  }

  /**
   * @param {object} turn
   * @param {object} ev /ws or SSE task event
   * @param {{ fromStream?: boolean }} [opts]
   */
  function note(turn, ev, opts) {
    const fromStream = !!(opts && opts.fromStream);
    if (!turn || turn.completionQueued || !ev) return { action: 'ignore' };
    if (ev.type && ev.type !== 'task') return { action: 'ignore' };
    if (ev.task_id == null || ev.task_id === '') return { action: 'ignore' };
    const id = String(ev.task_id);
    const known = turn.tasks.has(id);
    if (!known) {
      if (!fromStream && turn.intakeClosed) return { action: 'ignore' };
      const status = String(ev.status || '').toLowerCase();
      // A finished task that we never saw start is not this question — unless
      // it arrived on this ask's own stream, which is already scoped to it.
      if (!fromStream && !OPENING.has(status) && isTerminalStatus(status)) {
        return { action: 'ignore' };
      }
      // A /ws event may open a task only when it names THIS turn's conversation.
      // Stream events are already scoped to the ask that created the turn.
      if (!fromStream) {
        if (!turn.conversationId || !ev.conversation_id) return { action: 'ignore' };
        if (String(ev.conversation_id) !== String(turn.conversationId)) return { action: 'ignore' };
      }
    } else if (ev.conversation_id && turn.conversationId
      && String(ev.conversation_id) !== String(turn.conversationId)) {
      return { action: 'ignore' };
    }

    const task = apply(turn, ev);
    const status = String(ev.status || '').toLowerCase();
    if (status === 'slow' && !turn.slowQueued.has(id) && !allTerminal(turn)) {
      turn.slowQueued.add(id);
      const text = cleanForSpeech(formatAnnouncement('slow', task));
      const follow = decide(turn);
      return { action: 'progress', turn, task, text, follow };
    }
    return decide(turn) || { action: 'tracked', turn };
  }

  function noteWs(ev) {
    if (!ev || typeof ev !== 'object') return { action: 'ignore' };
    if (ev.type === 'snapshot' || ev.type === 'activity' || ev.type === 'task_log'
      || ev.type === 'aanya' || ev.type === 'hello') {
      return { action: 'ignore' };
    }
    if (ev.type !== 'task') return { action: 'ignore' };
    const id = ev.task_id != null ? String(ev.task_id) : '';
    if (id) {
      const owner = [...turns].reverse().find((t) => t.tasks.has(id) && !t.completionQueued);
      if (owner) return note(owner, ev, { fromStream: false });
    }
    const open = [...turns].reverse().find((t) => !t.intakeClosed && !t.completionQueued);
    if (!open) return { action: 'ignore' };
    return note(open, ev, { fromStream: false });
  }

  function markAckQueued(turn) {
    if (!turn) return { action: 'ignore' };
    turn.ackQueued = true;
    if (allTerminal(turn) && turn.sawTask && !turn.completionQueued) {
      turn.completionQueued = true;
      return { action: 'complete', turn, text: consolidatedSpeech(turn.tasks) };
    }
    if (turn.sawTask && !allTerminal(turn)) {
      turn.wantWorking = true;
      return { action: 'working', turn };
    }
    return { action: 'ack', turn };
  }

  function markStreamClosed(turn) {
    if (!turn) return { action: 'ignore' };
    turn.streamClosed = true;
    turn.intakeClosed = true;
    if (allTerminal(turn) && turn.sawTask && turn.ackQueued && !turn.completionQueued) {
      turn.completionQueued = true;
      return { action: 'complete', turn, text: consolidatedSpeech(turn.tasks) };
    }
    return { action: 'closed', turn, sawTask: turn.sawTask };
  }

  return {
    open,
    note,
    noteWs,
    markAckQueued,
    markStreamClosed,
    allTerminal,
    get turns() { return turns; },
  };
}

module.exports = {
  TERMINAL,
  isTerminalStatus,
  announcementKind,
  formatAnnouncement,
  cleanForSpeech,
  speechForAnswer,
  consolidatedSpeech,
  allTerminal,
  createTurnBook,
};

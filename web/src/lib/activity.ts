// Pure activity-line parsing/classification, ported from client/app.js
// (`parseActivityStep`, `classifyLine`, `stripAnsi`, `looksLikeBackgroundAck`).
// No DOM — these only ever produce plain data that components render.

import type { ThoughtStepData } from './types';

export function stripAnsi(s: unknown): string {
  return String(s || '').replace(/\u001b\[[0-9;]*m/g, '');
}

export type LogLevel = 'info' | 'error' | 'warn' | 'success';

export function classifyLine(text: string): LogLevel {
  const t = text.toLowerCase();
  if (t.includes('\u2717') || t.includes('error') || t.includes('failed') || t.includes('refused')) return 'error';
  if (t.includes('\u26a0') || t.includes('still working') || t.includes('slow')) return 'warn';
  if (t.includes('\u2713') || / done\b/.test(t) || t.startsWith('\u2713')) return 'success';
  return 'info';
}

export function looksLikeBackgroundAck(text: string | null | undefined): boolean {
  const t = (text || '').toLowerCase();
  return /background|started (it|a task|working)|i('ll| will) (get|work|check|look|handle)|working on (that|it|this)|i have started|kicked off|on it\b|task t\d+|t\d+\s+started/.test(t);
}

export function parseActivityStep(text: string, taskId?: string | null): ThoughtStepData {
  const raw = stripAnsi(text).replace(/\s+$/, '');
  const cleaned = raw
    .replace(/^\s*[\u2192\u279c]\s*/, '')
    .replace(/^\s*\u2503\s*t\d+\s+[^\s]*\s+/, '')
    .replace(/^\s*\u2503\s*t\d+\s+/, '')
    .replace(/^\s*\u21b3\s*/, '')
    .trim();

  let kind = 'info';
  let name = '';
  let args = '';
  let icon = '\u00b7';

  const toolUse = cleaned.match(/^using tool:\s*([a-zA-Z0-9_]+)\s*(?:\((.*)\))?/i);
  if (toolUse) {
    kind = 'tool';
    name = toolUse[1];
    args = toolUse[2] || '';
    icon = '\u2699';
  } else if (/^tool\s+\S+\s+failed/i.test(cleaned) || /\u2717\s*tool/i.test(cleaned)) {
    kind = 'tool-fail';
    const m = cleaned.match(/tool\s+([a-zA-Z0-9_]+)/i);
    name = m ? m[1] : '';
    args = cleaned;
    icon = '\u2717';
  } else if (/^tool\s+\S+\s+done/i.test(cleaned)) {
    kind = 'tool-done';
    const m = cleaned.match(/tool\s+([a-zA-Z0-9_]+)/i);
    name = m ? m[1] : '';
    icon = '\u2713';
  } else if (/thinking/i.test(cleaned)) {
    kind = 'thinking';
    args = cleaned;
    icon = '\u2026';
  } else if (/\u21b3/.test(raw) || /^\s{2,}/.test(raw)) {
    kind = 'sub';
    args = cleaned || raw.trim();
    icon = '\u21b3';
  } else if (/\u25b6|started|\u00bb\s*\[|reviewing/i.test(cleaned)) {
    kind = 'task';
    args = cleaned;
    icon = '\u25b6';
  } else if (/\u2713|done\b/i.test(cleaned) && /task|t\d+/i.test(raw)) {
    kind = 'task';
    args = cleaned;
    icon = '\u2713';
  } else if (/\u2717|error|failed|refused/i.test(cleaned)) {
    kind = 'error';
    args = cleaned;
    icon = '\u2717';
  } else {
    args = cleaned || raw.trim();
    icon = '\u00b7';
  }

  const taskMatch = raw.match(/\u2503\s*(t\d+)/) || raw.match(/\[(t\d+)\]/);
  const inferredTask = taskId || (taskMatch ? taskMatch[1] : null) || null;
  return { kind, name, args, icon, raw, taskId: inferredTask };
}

export function formatElapsed(sec: number | null | undefined): string {
  if (sec == null) return '';
  const s = Math.round(Number(sec));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  return r ? `${m}m ${r}s` : `${m}m`;
}

export function stripMarkdownForSpeech(text: string): string {
  return text
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/\*([^*]+)\*/g, '$1')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/^[-*]\s+/gm, '')
    .replace(/^\d+[.)]\s+/gm, '');
}

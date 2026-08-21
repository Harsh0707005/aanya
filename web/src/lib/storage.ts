// localStorage keys + small typed getters/setters. Ported from
// client/app.js's `LS` object (config: token + optional remote base URL,
// both local to this device) plus the keyboard-height memory key.
//
// Every read/write is guarded — private-mode Safari and SSR (no `window`)
// both throw on localStorage access, and none of this should ever crash
// render.

export const LS = {
  token: 'aanya_token',
  baseUrl: 'aanya_base_url',
  speak: 'aanya_speak_replies',
  lastConversation: 'aanya_last_conversation',
  kbHeight: 'aanya_kb_height',
} as const;

function hasStorage(): boolean {
  return typeof window !== 'undefined' && !!window.localStorage;
}

function safeGet(key: string): string | null {
  if (!hasStorage()) return null;
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function safeSet(key: string, value: string): void {
  if (!hasStorage()) return;
  try {
    window.localStorage.setItem(key, value);
  } catch {
    /* private mode / quota */
  }
}

function safeRemove(key: string): void {
  if (!hasStorage()) return;
  try {
    window.localStorage.removeItem(key);
  } catch {
    /* best-effort */
  }
}

export function getToken(): string {
  return safeGet(LS.token) || '';
}

export function setToken(value: string): void {
  safeSet(LS.token, value);
}

export function getBaseUrl(): string {
  return (safeGet(LS.baseUrl) || '').replace(/\/+$/, '');
}

export function setBaseUrl(value: string): void {
  safeSet(LS.baseUrl, value.replace(/\/+$/, ''));
}

export function getSpeak(): boolean {
  return safeGet(LS.speak) === '1';
}

export function setSpeak(value: boolean): void {
  safeSet(LS.speak, value ? '1' : '0');
}

export function getLastConversation(): string | null {
  return safeGet(LS.lastConversation);
}

export function setLastConversation(id: string | number): void {
  safeSet(LS.lastConversation, String(id));
}

export function clearLastConversation(): void {
  safeRemove(LS.lastConversation);
}

export function rememberedKeyboardHeight(fallbackFraction = 0.45): number {
  const stored = Number(safeGet(LS.kbHeight));
  if (Number.isFinite(stored) && stored > 80) return stored;
  if (typeof window === 'undefined') return 0;
  return Math.round(window.innerHeight * fallbackFraction);
}

export function setRememberedKeyboardHeight(px: number): void {
  safeSet(LS.kbHeight, String(Math.round(px)));
}

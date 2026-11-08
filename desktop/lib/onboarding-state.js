'use strict';

/**
 * Which signed-in person gets the first-run setup ("onboarding"), and when.
 *
 * Pure module — no Electron import, fs only under a directory the caller
 * hands in — so the rules are unit-testable with plain node
 * (desktop/scripts/test-onboarding-state.js), the same convention as
 * lib/walkthrough-state.js, whose shape this mirrors.
 *
 * Different from the update walkthrough in two ways:
 *   - it is keyed by PERSON, not by app version: a fresh install shows it, and
 *     so does a new account signing in on an existing profile;
 *   - quitting half-way shows it again next launch (someone who closed the
 *     window at step 2 never saw the apps step), capped at MAX_SHOWS so a
 *     person who keeps closing it is not nagged forever. Finishing or
 *     skipping is final for that person.
 *
 * Shape (schema 1), its own file next to settings.json:
 *   {
 *     "schema": 1,
 *     "users": {
 *       "<userKey>": { "status": "shown" | "completed" | "skipped",
 *                      "shows": 1, "at": "2026-10-21T...", "interests": ["email"] }
 *     }
 *   }
 */

const fs = require('fs');
const path = require('path');

const STATE_FILENAME = 'onboarding-state.json';
const SCHEMA = 1;
const MAX_SHOWS = 3;

const REASONS = {
  NEW_USER: 'new-user',           // never shown to this person
  RESUME: 'resume',               // shown before but neither finished nor skipped
  DONE: 'done',                   // finished or skipped
  GAVE_UP: 'gave-up',             // shown MAX_SHOWS times without an outcome
  NO_USER: 'no-user',             // nobody signed in
};

function statePath(userDataDir) {
  return path.join(userDataDir, STATE_FILENAME);
}

function emptyState() {
  return { schema: SCHEMA, users: {} };
}

/** Never throws: a missing or corrupt file reads as an empty state. */
function loadState(userDataDir) {
  try {
    const parsed = JSON.parse(fs.readFileSync(statePath(userDataDir), 'utf8'));
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return emptyState();
    const users = parsed.users && typeof parsed.users === 'object' && !Array.isArray(parsed.users)
      ? parsed.users
      : {};
    const clean = {};
    for (const [k, v] of Object.entries(users)) {
      if (!k || !v || typeof v !== 'object') continue;
      clean[k] = {
        status: ['shown', 'completed', 'skipped'].includes(v.status) ? v.status : 'shown',
        shows: Number.isFinite(v.shows) && v.shows > 0 ? Math.floor(v.shows) : 1,
        at: typeof v.at === 'string' ? v.at : null,
        interests: Array.isArray(v.interests) ? v.interests.filter((x) => typeof x === 'string') : [],
      };
    }
    const last = parsed.lastDecision && typeof parsed.lastDecision === 'object' ? parsed.lastDecision : null;
    return last ? { schema: SCHEMA, users: clean, lastDecision: last } : { schema: SCHEMA, users: clean };
  } catch {
    return emptyState();
  }
}

/** The state with a note of the latest launch decision (never changes who was shown what). */
function withDecision(state, { userKey, show, reason, version } = {}) {
  const base = state && typeof state === 'object' && state.users ? state : emptyState();
  return { ...base, lastDecision: { at: new Date().toISOString(), userKey: userKey || null, show: !!show, reason: reason || null, version: version || null } };
}

function saveState(userDataDir, state) {
  const file = statePath(userDataDir);
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(state, null, 2), { mode: 0o600 });
  fs.renameSync(tmp, file);
}

/**
 * A stable key for the signed-in person from an auth status payload
 * ({ mode, user }). A session user is keyed by id (falling back to email);
 * the legacy master-token mode is one shared "legacy" person; signed out is
 * null.
 */
function userKeyFor(auth) {
  if (!auth || typeof auth !== 'object') return null;
  if (auth.mode === 'legacy') return 'legacy';
  if (auth.mode !== 'session') return null;
  const u = auth.user || {};
  const id = u.id !== undefined && u.id !== null ? String(u.id).trim() : '';
  if (id) return `user:${id}`;
  const email = typeof u.email === 'string' ? u.email.trim().toLowerCase() : '';
  return email ? `email:${email}` : null;
}

/**
 * Decide whether to show setup to this person now, and what the state file
 * should look like afterwards (a show is counted the moment we decide to
 * show, so the cap holds across crashes too).
 *
 * @returns {{ show: boolean, reason: string, resume: boolean, interests: string[], nextState: object }}
 */
function decide({ userKey, state, now } = {}) {
  const base = state && typeof state === 'object' && state.users ? state : emptyState();
  const users = { ...(base.users || {}) };
  if (!userKey) {
    return { show: false, reason: REASONS.NO_USER, resume: false, interests: [], nextState: { schema: SCHEMA, users } };
  }
  const entry = users[userKey] || null;
  const stamp = (now ? new Date(now) : new Date()).toISOString();
  let show = false;
  let reason;
  let resume = false;
  if (!entry) {
    show = true;
    reason = REASONS.NEW_USER;
  } else if (entry.status === 'completed' || entry.status === 'skipped') {
    reason = REASONS.DONE;
  } else if ((entry.shows || 0) >= MAX_SHOWS) {
    reason = REASONS.GAVE_UP;
  } else {
    show = true;
    resume = true;
    reason = REASONS.RESUME;
  }
  if (show) {
    users[userKey] = {
      status: 'shown',
      shows: (entry ? entry.shows || 0 : 0) + 1,
      at: stamp,
      interests: entry ? entry.interests || [] : [],
    };
  }
  return { show, reason, resume, interests: entry ? entry.interests || [] : [], nextState: { schema: SCHEMA, users } };
}

/**
 * Record the outcome ('completed' | 'skipped'; anything else keeps 'shown')
 * and, when given, the interests the person picked. Unknown people get an
 * entry too, so a replay from the menu that ends in "completed" is remembered.
 */
function markOutcome(state, userKey, outcome, extra) {
  const base = state && typeof state === 'object' && state.users ? state : emptyState();
  const users = { ...(base.users || {}) };
  const key = typeof userKey === 'string' ? userKey.trim() : '';
  if (!key) return { schema: SCHEMA, users };
  const prev = users[key] || { status: 'shown', shows: 1, at: null, interests: [] };
  const o = outcome === 'completed' || outcome === 'skipped' ? outcome : prev.status;
  const interests = extra && Array.isArray(extra.interests)
    ? extra.interests.filter((x) => typeof x === 'string').slice(0, 12)
    : prev.interests || [];
  users[key] = { ...prev, status: o, interests, at: new Date().toISOString() };
  return { schema: SCHEMA, users };
}

/** Forget one person's outcome so setup shows again (the "run setup again" path needs no reset — it forces; this is for tests/support). */
function reset(state, userKey) {
  const base = state && typeof state === 'object' && state.users ? state : emptyState();
  const users = { ...(base.users || {}) };
  delete users[userKey];
  return { schema: SCHEMA, users };
}

module.exports = {
  STATE_FILENAME,
  SCHEMA,
  MAX_SHOWS,
  REASONS,
  statePath,
  emptyState,
  loadState,
  saveState,
  userKeyFor,
  decide,
  withDecision,
  markOutcome,
  reset,
};

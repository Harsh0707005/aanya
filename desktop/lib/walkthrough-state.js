'use strict';

/**
 * Which profile gets shown which version's first-run walkthrough.
 *
 * Pure module — no Electron import, and fs only under a directory the caller
 * hands in — so the rules are unit-testable with plain node
 * (desktop/scripts/test-walkthrough-state.js), same convention as lib/profile.js.
 *
 * The state lives in its OWN file rather than a key in settings.json on
 * purpose: it is bookkeeping about the profile, not a user preference, and a
 * settings write must never silently reset it.
 *
 * Shape (schema 1):
 *   {
 *     "schema": 1,
 *     "previousVersion": "1.0.23",   // last version this profile ran
 *     "seen": { "1.0.23": "shown" }  // version -> shown | completed | skipped
 *   }
 *
 * The rule: a walkthrough shows only when the app UPDATED to a version that
 * has one. A newly downloaded/installed app (empty profile) shows nothing.
 *
 * One deliberate refinement of "absence of a previous version = fresh
 * install": a profile that already existed BEFORE this launch (it has a
 * settings.json) is treated as an update, not a fresh install. Without that,
 * the first release to ever ship a walkthrough could never auto-show it for
 * anyone — no earlier build recorded a version to compare against. A truly
 * fresh download has no profile yet, so it still shows nothing.
 */

const fs = require('fs');
const path = require('path');

const STATE_FILENAME = 'walkthrough-state.json';
const SCHEMA = 1;

// Why the decision came out the way it did. Kept in the return value (and the
// log) so the update-only rule is observable rather than a leap of faith.
const REASONS = {
  FRESH_INSTALL: 'fresh-install',
  PRE_EXISTING_PROFILE: 'pre-existing-profile',
  UPDATED: 'updated',
  SAME_VERSION: 'same-version',
  NO_WALKTHROUGH: 'no-walkthrough',
  ALREADY_SEEN: 'already-seen',
  NO_VERSION: 'no-version',
};

function statePath(userDataDir) {
  return path.join(userDataDir, STATE_FILENAME);
}

function emptyState() {
  return { schema: SCHEMA, previousVersion: null, seen: {} };
}

/** Never throws: a missing or corrupt file reads as an empty state. */
function loadState(userDataDir) {
  try {
    const parsed = JSON.parse(fs.readFileSync(statePath(userDataDir), 'utf8'));
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return emptyState();
    const seen = parsed.seen && typeof parsed.seen === 'object' && !Array.isArray(parsed.seen)
      ? parsed.seen
      : {};
    return {
      schema: SCHEMA,
      previousVersion: typeof parsed.previousVersion === 'string' && parsed.previousVersion
        ? parsed.previousVersion
        : null,
      seen,
    };
  } catch {
    return emptyState();
  }
}

function saveState(userDataDir, state) {
  const file = statePath(userDataDir);
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(state, null, 2), { mode: 0o600 });
  fs.renameSync(tmp, file);
}

function hasSeen(state, version) {
  if (!state || !state.seen) return false;
  const v = state.seen[version];
  return v === 'shown' || v === 'completed' || v === 'skipped';
}

/**
 * Decide whether to show the current version's walkthrough, and what the state
 * file should look like afterwards.
 *
 * `seen` is recorded the moment we decide to show (not when the tour is
 * finished) so a quit or crash mid-tour can never re-trigger it — the user saw
 * it, and skipping or closing half-way counts as having seen it.
 *
 * @param {{ currentVersion: string, state?: object, hasWalkthrough?: boolean,
 *           profileExisted?: boolean }} opts
 * @returns {{ show: boolean, reason: string, previousVersion: string|null,
 *             nextState: object }}
 */
function decide({ currentVersion, state, hasWalkthrough = false, profileExisted = false } = {}) {
  const base = state && typeof state === 'object' ? state : emptyState();
  const previousVersion = typeof base.previousVersion === 'string' && base.previousVersion
    ? base.previousVersion
    : null;

  const current = typeof currentVersion === 'string' ? currentVersion.trim() : '';
  if (!current) {
    return { show: false, reason: REASONS.NO_VERSION, previousVersion, nextState: { ...base } };
  }

  let show = false;
  let reason;

  if (!previousVersion) {
    // No version was ever recorded for this profile.
    if (!profileExisted) reason = REASONS.FRESH_INSTALL;
    else if (!hasWalkthrough) reason = REASONS.NO_WALKTHROUGH;
    else if (hasSeen(base, current)) reason = REASONS.ALREADY_SEEN;
    else {
      show = true;
      reason = REASONS.PRE_EXISTING_PROFILE;
    }
  } else if (previousVersion === current) {
    reason = REASONS.SAME_VERSION;
  } else if (!hasWalkthrough) {
    reason = REASONS.NO_WALKTHROUGH;
  } else if (hasSeen(base, current)) {
    reason = REASONS.ALREADY_SEEN;
  } else {
    show = true;
    reason = REASONS.UPDATED;
  }

  const seen = { ...(base.seen || {}) };
  if (show) seen[current] = 'shown';

  return {
    show,
    reason,
    previousVersion,
    nextState: { schema: SCHEMA, previousVersion: current, seen },
  };
}

/** Record the final outcome for an already-shown version. Unknown versions are ignored. */
function markOutcome(state, version, outcome) {
  const base = state && typeof state === 'object' ? state : emptyState();
  const v = typeof version === 'string' ? version.trim() : '';
  const o = outcome === 'completed' || outcome === 'skipped' ? outcome : 'shown';
  if (!v || !hasSeen(base, v)) return { ...base, seen: { ...(base.seen || {}) } };
  return {
    schema: SCHEMA,
    previousVersion: base.previousVersion || null,
    seen: { ...(base.seen || {}), [v]: o },
  };
}

module.exports = {
  STATE_FILENAME,
  SCHEMA,
  REASONS,
  statePath,
  emptyState,
  loadState,
  saveState,
  hasSeen,
  decide,
  markOutcome,
};

'use strict';

/**
 * Explicit userData profile paths for the desktop app.
 *
 * Packaged and dev builds must NOT share Application Support directories —
 * they collide on Electron's SingletonLock and the packaged app silently
 * quits when a dev instance is already running. Paths are set explicitly
 * via app.setPath('userData', ...) before requestSingleInstanceLock().
 *
 * Pure module: no Electron import. Safe to unit-test with a temp appDataDir.
 */

const fs = require('fs');
const path = require('path');

const PACKAGED_DIR_NAME = 'aanya';
const DEV_DIR_NAME = 'aanya-dev';
const LEGACY_DEV_DIR_NAME = 'aanya-desktop';

function userDataDirName(isPackaged) {
  return isPackaged ? PACKAGED_DIR_NAME : DEV_DIR_NAME;
}

function resolveUserDataPath(appDataDir, isPackaged) {
  return path.join(appDataDir, userDataDirName(isPackaged));
}

/**
 * One-time copy of settings.json from the old shared profile dir into the
 * new dedicated dev dir. Never touches the packaged profile, never deletes
 * or modifies the legacy dir, never overwrites an existing new dir.
 *
 * @param {{ appDataDir: string, isPackaged: boolean, log?: (msg: string) => void }} opts
 * @returns {{ migrated: boolean, reason: string, from?: string, to?: string }}
 */
function migrateLegacyDevProfile({ appDataDir, isPackaged, log }) {
  const note = typeof log === 'function' ? log : () => {};

  if (isPackaged) {
    return { migrated: false, reason: 'packaged' };
  }

  const legacyDir = path.join(appDataDir, LEGACY_DEV_DIR_NAME);
  const newDir = path.join(appDataDir, DEV_DIR_NAME);
  const legacySettings = path.join(legacyDir, 'settings.json');
  const newSettings = path.join(newDir, 'settings.json');

  if (fs.existsSync(newDir)) {
    return { migrated: false, reason: 'already_exists', to: newDir };
  }

  if (!fs.existsSync(legacyDir)) {
    return { migrated: false, reason: 'no_legacy', from: legacyDir };
  }

  fs.mkdirSync(newDir, { recursive: true });

  if (fs.existsSync(legacySettings)) {
    fs.copyFileSync(legacySettings, newSettings);
    note(`migrated settings.json from ${legacyDir} → ${newDir}`);
    return { migrated: true, reason: 'copied_settings', from: legacyDir, to: newDir };
  }

  note(`created empty ${newDir} (legacy had no settings.json)`);
  return { migrated: true, reason: 'created_empty', from: legacyDir, to: newDir };
}

module.exports = {
  PACKAGED_DIR_NAME,
  DEV_DIR_NAME,
  LEGACY_DEV_DIR_NAME,
  userDataDirName,
  resolveUserDataPath,
  migrateLegacyDevProfile,
};
